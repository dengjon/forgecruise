#!/usr/bin/env python3
"""Standalone self-hosted Harness evaluation and LKG upgrade-restart orchestrator loop."""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import math
import os
import stat
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from forgecruise.config import (  # noqa: E402
    ConfigError,
    WorkspaceContext,
    find_workspace_root,
    list_workspace_projects,
    load_workspace_project_context,
    resolve_workspace,
    state_dir_path,
)
from forgecruise.ops.evaluator import (  # noqa: E402
    DEFAULT_EVAL_INTERVAL_SEC,
    DEFAULT_MAX_PENDING_PROPOSALS,
    DEFAULT_MIN_MERGES_FOR_EVAL,
    EvaluationRunResult,
    HarnessEvaluatorAdapter,
    SubprocessHarnessEvaluator,
    evaluate_and_materialize_proposals,
)
from forgecruise.ops.harness_brief import (  # noqa: E402
    BriefInputError,
    GitRunnerFn,
    HarnessEvaluationBrief,
    ServeMode,
    build_harness_evaluation_brief,
    fetch_remote_watch_branch,
)
from forgecruise.ops.lesson_curator import (  # noqa: E402
    DEFAULT_GARDEN_INTERVAL_SEC,
    DEFAULT_MIN_MERGES_FOR_GARDEN,
    GardenGitRunnerFn,
    LessonCuratorAdapter,
    LessonGardenRunResult,
    ProjectGardenState,
    SubprocessLessonCurator,
    build_lesson_garden_brief,
    garden_lessons_and_materialize,
    load_garden_state,
    save_garden_state,
)
from forgecruise.ops.lifecycle import (  # noqa: E402
    DEFAULT_DRAIN_TIMEOUT_SEC,
    DEFAULT_VERIFY_INTERVAL_SEC,
    DEFAULT_VERIFY_PROBES,
    MIN_DAEMON_INTERVAL_SEC,
    ProjectEvaluationState,
    SelfHostUpgradeController,
    UpgradeResult,
    clear_quarantine,
    load_self_evolve_state,
    save_self_evolve_state,
)
from forgecruise.projections import redact_payload, redact_text  # noqa: E402
from forgecruise.scheduler import OrchestratorLockError, ProcessFileLock  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_LOCK_CONTENDED = 3

DEFAULT_WATCH_BRANCH = "test/basic_func_v0.0.1"
DEFAULT_POLL_INTERVAL_SEC = 60.0
DEFAULT_SERVE_URL = "http://127.0.0.1:8787"
MAX_CYCLE_HISTORY = 50

ControllerFactoryFn = Callable[
    [Path, Sequence[WorkspaceContext], argparse.Namespace],
    SelfHostUpgradeController,
]


def _probe_lock_held_readonly(lock_path: Path) -> tuple[bool, str | None]:
    """Check whether `lock_path` is held WITHOUT creating files or writing lock metadata."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(lock_path, flags)
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return True, f"Refusing to follow symlink lock file: {lock_path}"
        return True, f"Cannot probe lock file {lock_path}: {exc}"

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return True, f"Lock path is not a regular file: {lock_path}"
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if isinstance(exc, BlockingIOError) or exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return True, f"Another self-evolve orchestrator holds {lock_path}"
            return True, f"Lock probe failed on {lock_path}: {exc}"
        else:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            return False, None
    finally:
        os.close(fd)


def _resolve_contexts(
    *,
    workspace_path: Path,
    project: str | None,
    all_projects: bool,
) -> tuple[Path, list[WorkspaceContext]]:
    """Resolve target workspace root and one or more `WorkspaceContext` instances."""
    resolved_start = workspace_path.expanduser().resolve()
    if all_projects:
        if project:
            raise ConfigError("Cannot combine `--all-projects` with `--project`.")
        ws_root = find_workspace_root(resolved_start)
        if ws_root is None:
            ctx = resolve_workspace(resolved_start, explicit_path=True)
            return ctx.workspace_root, [ctx]
        proj_ids = list_workspace_projects(ws_root)
        if not proj_ids:
            raise ConfigError(f"No projects registered in workspace {ws_root}")
        contexts = [load_workspace_project_context(ws_root, pid) for pid in proj_ids]
        return ws_root, contexts

    ctx = resolve_workspace(
        resolved_start,
        project=project,
        explicit_path=True,
    )
    return ctx.workspace_root, [ctx]


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for `scripts/self_evolve_loop.py`."""
    parser = argparse.ArgumentParser(
        prog="self_evolve_loop.py",
        description=(
            "Read-only Harness brief evaluator, guarded candidate Lesson/Spec proposer, "
            "and fenced LKG upgrade-restart orchestrator loop."
        ),
    )
    parser.add_argument(
        "--workspace-path",
        type=Path,
        default=Path("."),
        help="Path to the ForgeCruise control-plane workspace or single-repo root.",
    )
    parser.add_argument(
        "--project",
        type=str,
        default=None,
        help="Target project ID in a multi-project workspace.",
    )
    parser.add_argument(
        "--all-projects",
        action="store_true",
        help="Operate across all registered projects in the workspace.",
    )
    parser.add_argument(
        "--engine-repo",
        type=Path,
        default=REPO_ROOT,
        help="Path to the local ForgeCruise engine Git repository checkout.",
    )
    parser.add_argument(
        "--watch-branch",
        type=str,
        default=DEFAULT_WATCH_BRANCH,
        help=(
            "Remote branch watched for fast-forward engine drift "
            f"(default: {DEFAULT_WATCH_BRANCH})."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=("once", "loop"),
        default="once",
        help="Run a single evaluation/upgrade cycle (`once`) or continuous loop (`loop`).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL_SEC,
        help="Seconds to sleep between cycles in `--mode loop`.",
    )
    parser.add_argument(
        "--eval-interval",
        type=float,
        default=DEFAULT_EVAL_INTERVAL_SEC,
        help="Minimum seconds between Harness evaluations unless `--force-eval` is set.",
    )
    parser.add_argument(
        "--min-merges-for-eval",
        type=int,
        default=DEFAULT_MIN_MERGES_FOR_EVAL,
        help="Minimum newly merged runs required to trigger Harness evaluation.",
    )
    parser.add_argument(
        "--max-pending-proposals",
        type=int,
        default=DEFAULT_MAX_PENDING_PROPOSALS,
        help="Maximum total unapproved pending Specs (`draft` + `review_required`).",
    )
    parser.add_argument(
        "--drain-timeout-sec",
        type=float,
        default=DEFAULT_DRAIN_TIMEOUT_SEC,
        help="Maximum seconds to wait for graceful daemon drain before aborting upgrade.",
    )
    parser.add_argument("--verify-probes", type=int, default=DEFAULT_VERIFY_PROBES)
    parser.add_argument("--verify-interval-sec", type=float, default=DEFAULT_VERIFY_INTERVAL_SEC)
    parser.add_argument(
        "--serve-url",
        type=str,
        default=DEFAULT_SERVE_URL,
        help=f"Client probe base URL for `forgecruise serve` (default: {DEFAULT_SERVE_URL}).",
    )
    parser.add_argument(
        "--serve-mode",
        choices=("managed", "external", "none"),
        default=ServeMode.MANAGED.value,
        help=(
            "Ownership mode for `forgecruise serve`: `managed` (controller-owned upgrade), "
            "`external` (user-managed serve left untouched), or `none` (daemon-only)."
        ),
    )
    parser.add_argument(
        "--serve-host",
        type=str,
        default=None,
        help=(
            "Bind host for managed `forgecruise serve` (e.g. `0.0.0.0`), kept separate from "
            "`--serve-url` client health probe URL."
        ),
    )
    parser.add_argument(
        "--daemon-interval",
        type=float,
        default=None,
        help=(
            f"Optional poll interval (>= {MIN_DAEMON_INTERVAL_SEC}s) passed to managed "
            "`forgecruise run daemon --interval`."
        ),
    )
    parser.add_argument(
        "--no-fetch",
        action="store_true",
        help=(
            "Skip fetching `origin/<watch-branch>` before drift checks "
            "(`--dry-run` strictly implies `--no-fetch`)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Perform zero mutations (implies --no-fetch; no locks, state.json, specs, or git refs)."
        ),
    )
    parser.add_argument(
        "--no-auto-propose",
        action="store_true",
        help="Run Harness brief/evaluation without writing new candidate Lessons or Specs.",
    )
    parser.add_argument(
        "--no-auto-restart",
        action="store_true",
        help="Report engine commit drift without executing upgrade/restart.",
    )
    parser.add_argument(
        "--clear-quarantine",
        type=str,
        default=None,
        metavar="SHA",
        help="Remove a quarantined commit SHA from `self_evolve/state.json` and exit.",
    )
    parser.add_argument(
        "--force-eval",
        action="store_true",
        help="Bypass evaluation interval and minimum-merges cooldown checks.",
    )
    parser.add_argument(
        "--garden-lessons",
        action="store_true",
        help="Opt in to running the decoupled read-only LessonCurator gardening pass.",
    )
    parser.add_argument(
        "--garden-interval",
        type=float,
        default=DEFAULT_GARDEN_INTERVAL_SEC,
        help=(
            "Minimum seconds between LessonCurator gardening passes unless `--force-garden` "
            f"is set (default: {DEFAULT_GARDEN_INTERVAL_SEC:.0f})."
        ),
    )
    parser.add_argument(
        "--min-merges-for-garden",
        type=int,
        default=DEFAULT_MIN_MERGES_FOR_GARDEN,
        help=(
            "Minimum newly merged runs required to trigger LessonCurator gardening "
            f"(default: {DEFAULT_MIN_MERGES_FOR_GARDEN})."
        ),
    )
    parser.add_argument(
        "--force-garden",
        action="store_true",
        help="Bypass LessonCurator gardening interval and minimum-merges cooldown checks.",
    )
    parser.add_argument(
        "--runner",
        choices=("codex", "antigravity"),
        default="codex",
        help="Headless evaluator runner kind (`codex` or `antigravity`).",
    )
    parser.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        help="Optional cycle cap when running `--mode loop`.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_mode",
        help="Emit redacted structured JSON output to stdout.",
    )
    return parser


def _default_controller_factory(
    workspace_root: Path,
    contexts: Sequence[WorkspaceContext],
    args: argparse.Namespace,
) -> SelfHostUpgradeController:
    return SelfHostUpgradeController(
        workspace_root=workspace_root,
        project_contexts=contexts,
        engine_repo=args.engine_repo,
        watch_branch=args.watch_branch,
        serve_url=args.serve_url,
        serve_mode=ServeMode(getattr(args, "serve_mode", ServeMode.MANAGED.value)),
        serve_host=getattr(args, "serve_host", None),
        daemon_interval=getattr(args, "daemon_interval", None),
        all_projects=bool(args.all_projects),
        drain_timeout_sec=float(args.drain_timeout_sec),
        verify_probes=args.verify_probes,
        verify_interval_sec=args.verify_interval_sec,
    )


def _adapt_harness_git_runner_for_garden(
    git_runner: GitRunnerFn | None,
) -> GardenGitRunnerFn | None:
    """Adapt `harness_brief.GitRunnerFn` (subcommand args) for `collect_lesson_git_audit`."""
    if git_runner is None:
        return None

    def _wrapped(
        argv: list[str],
        repo_dir: Path,
        timeout_sec: float,
    ) -> subprocess.CompletedProcess[Any]:
        sub_args = list(argv)
        if sub_args and sub_args[0] == "git":
            sub_args = sub_args[1:]
        while len(sub_args) >= 2 and sub_args[0] == "-c":
            sub_args = sub_args[2:]
        return git_runner(sub_args, repo_dir, timeout_sec)

    return _wrapped


def run_single_cycle(
    *,
    workspace_root: Path,
    contexts: Sequence[WorkspaceContext],
    args: argparse.Namespace,
    evaluator: HarnessEvaluatorAdapter | None = None,
    curator: LessonCuratorAdapter | None = None,
    controller: SelfHostUpgradeController | None = None,
    git_runner: GitRunnerFn | None = None,
) -> dict[str, Any]:
    """Execute one complete observe -> evaluate/propose -> garden -> upgrade/restart cycle."""
    se_state_dir = state_dir_path(workspace_root) / "self_evolve"
    state_path = se_state_dir / "state.json"
    state = load_self_evolve_state(state_path)
    serve_mode = ServeMode(getattr(args, "serve_mode", ServeMode.MANAGED.value))

    # Fetch remote watch branch ONCE per cycle before the per-project brief loop.
    # Strictly skipped in --dry-run (implies --no-fetch) or when --no-fetch is set.
    should_fetch = (not bool(args.dry_run)) and (not bool(getattr(args, "no_fetch", False)))
    if should_fetch:
        fetch_remote_watch_branch(
            args.engine_repo,
            args.watch_branch,
            git_runner=git_runner,
        )

    active_evaluator: HarnessEvaluatorAdapter | None = evaluator
    garden_enabled = bool(getattr(args, "garden_lessons", False))
    active_curator: LessonCuratorAdapter | None = curator
    garden_state_path = se_state_dir / "garden_state.json"
    garden_lock_path = se_state_dir / "garden.lock"
    garden_git_runner = _adapt_harness_git_runner_for_garden(git_runner) if garden_enabled else None

    active_controller = (
        controller
        if controller is not None
        else _default_controller_factory(workspace_root, contexts, args)
    )

    briefs: list[HarnessEvaluationBrief] = []
    eval_results: list[EvaluationRunResult] = []
    evaluation_errors: dict[str, str] = {}
    garden_results: list[LessonGardenRunResult] = []
    garden_errors: dict[str, str] = {}
    allow_legacy_fallback = len(contexts) == 1 and not state.project_evaluations
    legacy_last_evaluated_at = state.last_evaluated_at
    legacy_last_merged_count = state.last_merged_count

    for ctx in contexts:
        proj_key = ctx.project_id or ctx.config.project_name
        try:
            if active_evaluator is None:
                active_evaluator = SubprocessHarnessEvaluator(runner_kind=args.runner)
            brief = build_harness_evaluation_brief(
                ctx,
                engine_repo=args.engine_repo,
                watch_branch=args.watch_branch,
                all_projects=bool(args.all_projects),
                self_evolve_state_path=state_path,
                git_runner=git_runner,
                fetch_remote=False,
                serve_mode=serve_mode,
            )
            briefs.append(brief)

            proj_eval = state.project_evaluations.get(proj_key)
            if proj_eval is not None:
                prev_evaluated_at = proj_eval.last_evaluated_at
                prev_merged_count = proj_eval.last_merged_count
            elif allow_legacy_fallback:
                prev_evaluated_at = legacy_last_evaluated_at
                prev_merged_count = legacy_last_merged_count
            else:
                prev_evaluated_at = None
                prev_merged_count = 0

            eval_res = evaluate_and_materialize_proposals(
                ctx,
                brief,
                active_evaluator,
                watch_branch=args.watch_branch,
                last_evaluated_at=prev_evaluated_at,
                last_merged_count=prev_merged_count,
                eval_interval_sec=float(args.eval_interval),
                min_merges_for_eval=int(args.min_merges_for_eval),
                max_pending_proposals=int(args.max_pending_proposals),
                force_eval=bool(args.force_eval),
                auto_propose=not bool(args.no_auto_propose),
                dry_run=bool(args.dry_run),
            )
            eval_results.append(eval_res)
            if eval_res.evaluated and not args.dry_run:
                state.project_evaluations[proj_key] = ProjectEvaluationState(
                    last_evaluated_run_id=brief.latest_run_id,
                    last_evaluated_at=eval_res.evaluated_at,
                    last_merged_count=brief.merged_runs_count,
                )
                state.last_evaluated_at = eval_res.evaluated_at
                if brief.latest_run_id is not None:
                    state.last_evaluated_run_id = brief.latest_run_id
                state.last_merged_count = sum(
                    entry.last_merged_count for entry in state.project_evaluations.values()
                )
                # Preserve completed evaluations even if the independent gardening pass fails.
                save_self_evolve_state(state_path, state, state_dir=se_state_dir)
        except (BriefInputError, ConfigError, OSError, RuntimeError, ValueError) as exc:
            evaluation_errors[proj_key] = redact_text(str(exc)) or type(exc).__name__

        if garden_enabled:
            try:

                def _execute_project_garden(
                    target_ctx: WorkspaceContext,
                    target_proj_key: str,
                ) -> LessonGardenRunResult:
                    nonlocal active_curator
                    if active_curator is None and not bool(args.dry_run):
                        active_curator = SubprocessLessonCurator(runner_kind=args.runner)
                    garden_state = load_garden_state(garden_state_path)
                    garden_brief = build_lesson_garden_brief(
                        target_ctx,
                        watch_branch=args.watch_branch,
                        git_runner=garden_git_runner,
                    )
                    proj_garden = garden_state.projects.get(target_proj_key)
                    res = garden_lessons_and_materialize(
                        target_ctx,
                        garden_brief,
                        active_curator,
                        watch_branch=args.watch_branch,
                        last_gardened_at=proj_garden.last_gardened_at if proj_garden else None,
                        last_gardened_merged_count=(
                            proj_garden.last_gardened_merged_count if proj_garden else 0
                        ),
                        garden_interval_sec=float(
                            getattr(args, "garden_interval", DEFAULT_GARDEN_INTERVAL_SEC)
                        ),
                        min_merges_for_garden=int(
                            getattr(args, "min_merges_for_garden", DEFAULT_MIN_MERGES_FOR_GARDEN)
                        ),
                        max_pending_proposals=int(args.max_pending_proposals),
                        force_garden=bool(getattr(args, "force_garden", False)),
                        auto_propose=not bool(args.no_auto_propose),
                        dry_run=bool(args.dry_run),
                    )
                    if res.gardened and not args.dry_run:
                        garden_state.projects[target_proj_key] = ProjectGardenState(
                            last_gardened_at=res.gardened_at,
                            last_gardened_merged_count=garden_brief.merged_runs_count,
                            last_report_path=res.report_path,
                        )
                        save_garden_state(garden_state_path, garden_state, state_dir=se_state_dir)
                    return res

                if bool(args.dry_run):
                    garden_res = _execute_project_garden(ctx, proj_key)
                else:
                    with ProcessFileLock(
                        garden_lock_path,
                        mode="self_evolve_garden",
                        skip_if_locked=True,
                        scope=f"lesson-garden:{workspace_root.name}",
                    ) as glock:
                        if glock.skipped:
                            garden_res = LessonGardenRunResult(
                                gardened=False,
                                skipped=True,
                                skip_reason=redact_text(
                                    f"garden_lock_contended: {glock.holder_details}"
                                ),
                                dry_run=False,
                            )
                        else:
                            garden_res = _execute_project_garden(ctx, proj_key)
            except (
                BriefInputError,
                ConfigError,
                OrchestratorLockError,
                OSError,
                RuntimeError,
                ValueError,
            ) as exc:
                garden_errors[proj_key] = redact_text(str(exc)) or type(exc).__name__
                continue
            garden_results.append(garden_res)

    upgrade_result: UpgradeResult | None = None
    if briefs and not args.no_auto_restart and not evaluation_errors:
        primary_drift = briefs[0].engine_drift
        upgrade_result = active_controller.apply_upgrade(
            primary_drift,
            dry_run=bool(args.dry_run),
        )

    cycle_ok = (upgrade_result is None or not upgrade_result.escalated) and not evaluation_errors
    payload: dict[str, Any] = {
        "ok": cycle_ok,
        "dry_run": bool(args.dry_run),
        "workspace_root": str(workspace_root),
        "projects": [c.project_id or c.config.project_name for c in contexts],
        "briefs": [b.model_dump(mode="json") for b in briefs],
        "evaluations": [r.model_dump(mode="json") for r in eval_results],
        "gardens": [r.model_dump(mode="json") for r in garden_results],
        "upgrade": upgrade_result.model_dump(mode="json") if upgrade_result is not None else None,
    }
    if evaluation_errors:
        payload["evaluation_errors"] = evaluation_errors
    if garden_errors:
        payload["garden_errors"] = garden_errors
    sanitized: dict[str, Any] = redact_payload(payload)
    return sanitized


def _emit_output(payload: dict[str, Any], *, json_mode: bool) -> None:
    redacted = redact_payload(payload)
    if json_mode:
        sys.stdout.write(json.dumps(redacted, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
        return

    if not redacted.get("ok"):
        err_detail = redacted.get("error")
        if not err_detail and isinstance(redacted.get("cycles"), list):
            parts: list[str] = []
            for cyc in redacted["cycles"]:
                if not isinstance(cyc, dict):
                    continue
                if cyc.get("evaluation_errors"):
                    for proj, msg in cyc["evaluation_errors"].items():
                        parts.append(f"{proj}: {msg}")
                elif isinstance(cyc.get("upgrade"), dict) and cyc["upgrade"].get("escalated"):
                    parts.append(str(cyc["upgrade"].get("reason") or "upgrade escalated"))
                elif cyc.get("error"):
                    parts.append(str(cyc["error"]))
            err_detail = "; ".join(parts) if parts else "unknown error"
        sys.stderr.write(f"ERROR: {redact_text(str(err_detail or 'unknown error'))}\n")
        return

    if "cleared_quarantine" in redacted:
        cleared = redacted["cleared_quarantine"]
        sha = redacted.get("sha", "")
        msg = f"Cleared quarantine for {sha}" if cleared else f"SHA {sha} was not quarantined"
        sys.stdout.write(redact_text(msg) + "\n")
        return

    cycles = redacted.get("cycles")
    if isinstance(cycles, list):
        for idx, cycle in enumerate(cycles, start=1):
            if not cycle.get("ok", True):
                sys.stdout.write(
                    f"[cycle {idx}] projects={','.join(cycle.get('projects', []))} "
                    f"error={redact_text(str(cycle.get('error') or 'unknown error'))}\n"
                )
                continue
            upgrade = cycle.get("upgrade") or {}
            evals = cycle.get("evaluations") or []
            gardens = cycle.get("gardens") or []
            garden_suffix = f" gardens={len(gardens)}" if gardens else ""
            sys.stdout.write(
                f"[cycle {idx}] projects={','.join(cycle.get('projects', []))} "
                f"evaluations={len(evals)}{garden_suffix} "
                f"upgrade={upgrade.get('outcome', 'skipped')}\n"
            )


def main(
    argv: Sequence[str] | None = None,
    *,
    evaluator: HarnessEvaluatorAdapter | None = None,
    curator: LessonCuratorAdapter | None = None,
    controller_factory: ControllerFactoryFn | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    git_runner: GitRunnerFn | None = None,
    max_cycle_history: int = MAX_CYCLE_HISTORY,
) -> int:
    """CLI entrypoint for the standalone self-evolve orchestrator loop."""
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_USAGE
        return code

    if (
        not math.isfinite(args.poll_interval)
        or not math.isfinite(args.eval_interval)
        or not math.isfinite(args.garden_interval)
        or not math.isfinite(args.drain_timeout_sec)
        or args.poll_interval < 0
        or args.eval_interval < 0
        or args.garden_interval < 0
        or args.min_merges_for_garden < 0
        or args.drain_timeout_sec <= 0
    ):
        _emit_output(
            {
                "ok": False,
                "error": "Interval/timeout flags must be finite and non-negative (drain > 0).",
            },
            json_mode=bool(args.json_mode),
        )
        return EXIT_USAGE

    if args.daemon_interval is not None and (
        not math.isfinite(args.daemon_interval) or args.daemon_interval < MIN_DAEMON_INTERVAL_SEC
    ):
        _emit_output(
            {
                "ok": False,
                "error": f"`--daemon-interval` must be finite and >= {MIN_DAEMON_INTERVAL_SEC}.",
            },
            json_mode=bool(args.json_mode),
        )
        return EXIT_USAGE

    if args.max_cycles is not None and args.max_cycles < 1:
        _emit_output(
            {"ok": False, "error": "`--max-cycles` must be >= 1."},
            json_mode=bool(args.json_mode),
        )
        return EXIT_USAGE

    try:
        workspace_root, contexts = _resolve_contexts(
            workspace_path=args.workspace_path,
            project=args.project,
            all_projects=bool(args.all_projects),
        )
    except ConfigError as exc:
        _emit_output(
            {"ok": False, "error": redact_text(str(exc))},
            json_mode=bool(args.json_mode),
        )
        return EXIT_USAGE

    se_state_dir = state_dir_path(workspace_root) / "self_evolve"
    lock_path = se_state_dir / "orchestrator.lock"
    state_path = se_state_dir / "state.json"

    if args.clear_quarantine:
        if args.dry_run:
            _emit_output(
                {
                    "ok": True,
                    "dry_run": True,
                    "cleared_quarantine": False,
                    "sha": args.clear_quarantine,
                    "detail": "Skipped mutation in --dry-run",
                },
                json_mode=bool(args.json_mode),
            )
            return EXIT_OK
        try:
            with ProcessFileLock(
                lock_path,
                mode="self_evolve_orchestrator",
                skip_if_locked=True,
                scope="self_evolve",
            ) as lock:
                if lock.skipped:
                    _emit_output(
                        {
                            "ok": False,
                            "error": f"Orchestrator lock contended: {lock.holder_details}",
                        },
                        json_mode=bool(args.json_mode),
                    )
                    return EXIT_LOCK_CONTENDED
                removed = clear_quarantine(
                    state_path, args.clear_quarantine, state_dir=se_state_dir
                )
        except (ValueError, OSError, OrchestratorLockError) as exc:
            _emit_output(
                {"ok": False, "error": redact_text(str(exc))},
                json_mode=bool(args.json_mode),
            )
            return EXIT_ERROR
        _emit_output(
            {
                "ok": True,
                "cleared_quarantine": removed,
                "sha": args.clear_quarantine,
            },
            json_mode=bool(args.json_mode),
        )
        return EXIT_OK

    def _execute_cycles() -> int:
        factory = controller_factory or _default_controller_factory
        cycle_contexts = contexts
        controller = factory(workspace_root, cycle_contexts, args)
        mode: Literal["once", "loop"] = args.mode
        max_cycles = 1 if mode == "once" else args.max_cycles
        cycles_output: deque[dict[str, Any]] = deque(maxlen=max(1, max_cycle_history))
        escalated = False
        cycle_num = 0
        try:
            while True:
                cycle_num += 1
                try:
                    if args.all_projects and cycle_num > 1:
                        root, cycle_contexts = _resolve_contexts(
                            workspace_path=args.workspace_path,
                            project=args.project,
                            all_projects=True,
                        )
                        if root != workspace_root:
                            raise ConfigError("Workspace root changed during loop")
                        controller = factory(workspace_root, cycle_contexts, args)
                    cycle_res = run_single_cycle(
                        workspace_root=workspace_root,
                        contexts=cycle_contexts,
                        args=args,
                        evaluator=evaluator,
                        curator=curator,
                        controller=controller,
                        git_runner=git_runner,
                    )
                    cycles_output.append(cycle_res)
                    if not cycle_res["ok"]:
                        escalated = True
                        upgrade_info = cycle_res.get("upgrade")
                        if isinstance(upgrade_info, dict) and upgrade_info.get("escalated"):
                            reason = upgrade_info.get("reason") or "upgrade escalated"
                            print(
                                f"[cycle {cycle_num}] upgrade escalated: {reason}",
                                file=sys.stderr,
                                flush=True,
                            )
                    for project, error in cycle_res.get("evaluation_errors", {}).items():
                        sys.stderr.write(
                            f"[cycle {cycle_num}] evaluation failed for {project}: {error}\n"
                        )
                        sys.stderr.flush()
                    for project, error in cycle_res.get("garden_errors", {}).items():
                        sys.stderr.write(
                            f"[cycle {cycle_num}] gardening failed for {project}: {error}\n"
                        )
                        sys.stderr.flush()
                except BriefInputError as exc:
                    err_msg = redact_text(str(exc))
                    if mode == "once":
                        _emit_output(
                            {"ok": False, "error": err_msg, "cycles": list(cycles_output)},
                            json_mode=bool(args.json_mode),
                        )
                        return EXIT_ERROR
                    error_cycle: dict[str, Any] = redact_payload(
                        {
                            "ok": False,
                            "cycle": cycle_num,
                            "dry_run": bool(args.dry_run),
                            "workspace_root": str(workspace_root),
                            "projects": [c.project_id or c.config.project_name for c in contexts],
                            "error": err_msg,
                        }
                    )
                    cycles_output.append(error_cycle)
                    sys.stderr.write(f"[cycle {cycle_num}] transient error: {err_msg}\n")
                    sys.stderr.flush()

                if max_cycles is not None and cycle_num >= max_cycles:
                    break
                if args.poll_interval > 0:
                    sleep_fn(float(args.poll_interval))
        except KeyboardInterrupt:
            _emit_output(
                {"ok": False, "error": "Interrupted", "cycles": list(cycles_output)},
                json_mode=bool(args.json_mode),
            )
            return 130
        except (ConfigError, ValueError, OSError, RuntimeError) as exc:
            _emit_output(
                {"ok": False, "error": redact_text(str(exc)), "cycles": list(cycles_output)},
                json_mode=bool(args.json_mode),
            )
            return EXIT_ERROR

        _emit_output(
            {"ok": not escalated, "dry_run": bool(args.dry_run), "cycles": list(cycles_output)},
            json_mode=bool(args.json_mode),
        )
        return EXIT_ERROR if escalated else EXIT_OK

    if args.dry_run:
        # Strictly zero lock metadata writes in --dry-run!
        held, reason = _probe_lock_held_readonly(lock_path)
        if held:
            _emit_output(
                {"ok": False, "error": redact_text(reason or "Orchestrator lock contended")},
                json_mode=bool(args.json_mode),
            )
            return EXIT_LOCK_CONTENDED
        return _execute_cycles()

    try:
        with ProcessFileLock(
            lock_path,
            mode="self_evolve_orchestrator",
            skip_if_locked=True,
            scope="self_evolve",
        ) as lock:
            if lock.skipped:
                _emit_output(
                    {
                        "ok": False,
                        "error": redact_text(
                            f"Another self-evolve orchestrator holds {lock_path}: "
                            f"{lock.holder_details}"
                        ),
                    },
                    json_mode=bool(args.json_mode),
                )
                return EXIT_LOCK_CONTENDED
            return _execute_cycles()
    except (OrchestratorLockError, OSError) as exc:
        _emit_output(
            {"ok": False, "error": redact_text(str(exc))},
            json_mode=bool(args.json_mode),
        )
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
