"""PlanFerry 0.3 CLI first-class entry point.

Command surface (docs/architecture.md):
  init / doctor / plan / review / approve / run / status /
  accept / return / exception / harness / sim (+ daemon)

Supports `--json` machine-readable output and deterministic exit codes:
  0 success, 2 validation, 3 conflict (412/409), 4 forbidden/gate, 5 infra, 6 budget fuse.
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from planferry import __version__
from planferry.errors import ExitCode, NotFoundError, PlanFerryError, ValidationError
from planferry.git_native import export_plan_file
from planferry.models import Actor, ActorRole, Clause, DecisionAction, PlanDraft
from planferry.runtime import (
    build_local_engine,
    load_local_config,
    resolve_state_dir,
    save_local_config,
)
from planferry.sim.runner import run_l0_simulation


def _emit_output(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    elif isinstance(payload, dict):
        for k, v in payload.items():
            if isinstance(v, (dict, list)):
                print(f"{k}: {json.dumps(v, ensure_ascii=False, default=str)}")
            else:
                print(f"{k}: {v}")
    else:
        print(payload)


def _actor_from_args(args: argparse.Namespace) -> Actor:
    role_raw = getattr(args, "role", "engineer") or "engineer"
    try:
        role = ActorRole(role_raw)
    except ValueError as exc:
        raise ValidationError(f"Unknown actor role: {role_raw!r}") from exc
    return Actor(actor_id=getattr(args, "actor", "local-engineer") or "local-engineer", role=role)


def _check_binary_version(cmd: list[str]) -> tuple[bool, str]:
    exe = shutil.which(cmd[0])
    if not exe:
        return False, f"{cmd[0]} not found in PATH"
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
        out = (proc.stdout or proc.stderr).strip().splitlines()
        return proc.returncode == 0, out[0] if out else "ok"
    except Exception as exc:
        return False, str(exc)


def _cmd_init(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    state_dir = resolve_state_dir(args.state_dir)
    repo_path = str(Path(args.repo_path).resolve()) if args.repo_path else str(Path.cwd().resolve())
    project_id = args.project_id or Path(repo_path).name or "default-project"
    project_name = args.name or project_id

    engine, resolved_state, token = build_local_engine(state_dir)
    try:
        actor = _actor_from_args(args)
        project = engine.repo.get_project(project_id)
        if project is None:
            project = engine.create_project(
                project_id=project_id,
                name=project_name,
                repo_path=repo_path,
                vcs_adapter=args.adapter,
                default_branch=args.default_branch,
                actor=actor,
            )
        plans_dir = Path(repo_path) / ".planferry" / "plans"
        plans_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = save_local_config(
            resolved_state,
            {
                "project_id": project.project_id,
                "repo_path": repo_path,
                "vcs_adapter": project.vcs_adapter,
                "default_branch": project.default_branch,
                "state_dir": str(resolved_state),
            },
        )
        return (
            {
                "initialized": True,
                "project_id": project.project_id,
                "vcs_adapter": project.vcs_adapter,
                "state_dir": str(resolved_state),
                "db_path": str(resolved_state / "planferry.db"),
                "object_store": str(resolved_state / "objects"),
                "plans_dir": str(plans_dir),
                "config_path": str(cfg_path),
                "token_configured": bool(token),
                "schema_version": engine.repo.schema_version(),
            },
            int(ExitCode.SUCCESS),
        )
    finally:
        engine.repo.close()


def _cmd_doctor(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    py_ok = sys.version_info >= (3, 11)
    git_ok, git_ver = _check_binary_version(["git", "--version"])
    codex_ok, codex_ver = _check_binary_version(["codex", "--version"])

    hooks_isolation_ok = False
    if git_ok:
        proc = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        hooks_isolation_ok = proc.returncode == 0

    state_dir = resolve_state_dir(args.state_dir)
    cfg = load_local_config(state_dir)
    checks = {
        "python": {
            "ok": py_ok,
            "version": platform.python_version(),
            "advice": "" if py_ok else "Upgrade Python to >= 3.11",
        },
        "git": {
            "ok": git_ok,
            "version": git_ver,
            "advice": "" if git_ok else "Install git >= 2.30",
        },
        "worktree_hooks_isolation": {
            "ok": hooks_isolation_ok,
            "advice": ""
            if hooks_isolation_ok
            else "Ensure git supports -c core.hooksPath=/dev/null",
        },
        "codex_cli": {
            "ok": codex_ok,
            "optional_in_s0": True,
            "version": codex_ver,
            "advice": "" if codex_ok else "Install Codex CLI before S2 real-agent integration",
        },
        "local_state": {
            "ok": (state_dir / "planferry.db").exists(),
            "state_dir": str(state_dir),
            "initialized_project": cfg.get("project_id"),
            "advice": "" if (state_dir / "planferry.db").exists() else "Run 'planferry init'",
        },
    }
    required_ok = py_ok and git_ok and hooks_isolation_ok
    result = {
        "version": __version__,
        "healthy": required_ok,
        "merge_tier_default": "local-sim",
        "checks": checks,
    }
    return result, int(ExitCode.SUCCESS if required_ok else ExitCode.INFRA)


def _cmd_plan(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    engine, state_dir, _ = build_local_engine(args.state_dir)
    try:
        cfg = load_local_config(state_dir)
        actor = _actor_from_args(args)
        sub = args.plan_cmd

        if sub == "new":
            project_id = args.project_id or cfg.get("project_id")
            if not project_id:
                raise ValidationError("No project initialized; pass --project-id or run init")
            clauses = [
                Clause(
                    clause_id="C1",
                    title=args.clause_title or "Primary deliverable",
                    description=args.clause_desc or "Implement specified behavior",
                    acceptance_criteria=["Deterministic verification commands pass"],
                )
            ]
            draft = PlanDraft(
                title=args.title,
                summary=args.summary or "",
                clauses=clauses,
                target_branch=args.target_branch or "main",
                designated_acceptor=args.acceptor,
            )
            plan = engine.create_plan(
                project_id=project_id,
                plan_id=args.plan_id,
                draft=draft,
                actor=actor,
            )
            if args.export_path:
                export_plan_file(plan, args.export_path)
            return plan.model_dump(mode="json"), int(ExitCode.SUCCESS)

        if sub == "import":
            project_id = args.project_id or cfg.get("project_id")
            if not project_id:
                raise ValidationError("No project initialized; pass --project-id or run init")
            plan = engine.import_git_plan(
                project_id=project_id,
                file_path=args.file,
                actor=actor,
                expected_etag=args.if_match,
            )
            return plan.model_dump(mode="json"), int(ExitCode.SUCCESS)

        if sub == "export":
            plan, written = engine.export_git_plan(plan_id=args.plan_id, file_path=args.file)
            return {
                "plan_id": plan.plan_id,
                "etag": plan.etag,
                "exported_to": str(written),
            }, int(ExitCode.SUCCESS)

        if sub == "show":
            plan = engine.repo.get_plan(args.plan_id)
            if plan is None:
                raise NotFoundError(f"Plan {args.plan_id!r} not found")
            revs = engine.repo.list_revisions(args.plan_id)
            return {
                "plan": plan.model_dump(mode="json"),
                "revisions": [r.model_dump(mode="json") for r in revs],
            }, int(ExitCode.SUCCESS)

        if sub == "list":
            project_id = args.project_id or cfg.get("project_id")
            plans = engine.repo.list_plans(project_id)
            return {"plans": [p.model_dump(mode="json") for p in plans]}, int(ExitCode.SUCCESS)

        if sub == "diff":
            plan = engine.repo.get_plan(args.plan_id)
            if plan is None:
                raise NotFoundError(f"Plan {args.plan_id!r} not found")
            revs = engine.repo.list_revisions(args.plan_id)
            return {
                "plan_id": plan.plan_id,
                "draft_digest": plan.draft.content_digest(),
                "latest_revision_id": revs[-1].revision_id if revs else None,
                "latest_revision_digest": revs[-1].content_digest if revs else None,
                "dirty": (revs[-1].content_digest != plan.draft.content_digest()) if revs else True,
            }, int(ExitCode.SUCCESS)

        if sub == "freeze":
            rev = engine.create_revision(
                plan_id=args.plan_id,
                actor=actor,
                supersedes_revision_id=args.supersedes,
            )
            return rev.model_dump(mode="json"), int(ExitCode.SUCCESS)

        raise ValidationError(f"Unknown plan subcommand: {sub!r}")
    finally:
        engine.repo.close()


def _cmd_review(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    engine, _, _ = build_local_engine(args.state_dir)
    try:
        actor = _actor_from_args(args)
        sub = args.review_cmd
        if sub == "comment":
            comment = engine.add_comment(
                plan_id=args.plan_id,
                clause_id=args.clause,
                body=args.body,
                blocking=args.blocking,
                actor=actor,
            )
            return comment.model_dump(mode="json"), int(ExitCode.SUCCESS)
        if sub == "resolve-comment":
            comment = engine.resolve_comment(comment_id=args.comment_id, actor=actor)
            return comment.model_dump(mode="json"), int(ExitCode.SUCCESS)
        if sub == "list":
            comments = engine.repo.list_comments(args.plan_id)
            return {"comments": [c.model_dump(mode="json") for c in comments]}, int(
                ExitCode.SUCCESS
            )
        raise ValidationError(f"Unknown review subcommand: {sub!r}")
    finally:
        engine.repo.close()


def _cmd_approve(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    engine, _, _ = build_local_engine(args.state_dir)
    try:
        actor = _actor_from_args(args)
        rev = engine.repo.get_revision(args.revision_id)
        if rev is None:
            # Convenience: if user passed a plan_id without @rN, create a revision first if --freeze
            if args.freeze:
                rev = engine.create_revision(
                    plan_id=args.revision_id,
                    actor=actor,
                    supersedes_revision_id=args.supersede,
                )
            else:
                raise NotFoundError(f"Revision {args.revision_id!r} not found")
        expected_digest = args.digest or rev.content_digest
        approval, run, affected = engine.approve_revision(
            revision_id=rev.revision_id,
            expected_digest=expected_digest,
            actor=actor,
            solo_mode=args.solo,
            supersedes_revision_id=args.supersede,
        )
        return {
            "approval": approval.model_dump(mode="json"),
            "run": run.model_dump(mode="json"),
            "affected_downstream": affected,
        }, int(ExitCode.SUCCESS)
    finally:
        engine.repo.close()


def _cmd_run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    engine, state_dir, _ = build_local_engine(args.state_dir)
    try:
        cfg = load_local_config(state_dir)
        actor = _actor_from_args(args)
        sub = args.run_cmd
        if sub == "list":
            runs = engine.repo.list_runs(args.project_id or cfg.get("project_id"))
            return {"runs": [r.model_dump(mode="json") for r in runs]}, int(ExitCode.SUCCESS)
        if sub == "show":
            run = engine.repo.get_run(args.run_id)
            if run is None:
                raise NotFoundError(f"Run {args.run_id!r} not found")
            return {
                "run": run.model_dump(mode="json"),
                "attempts": [
                    a.model_dump(mode="json") for a in engine.repo.list_attempts(run.run_id)
                ],
                "bundles": [
                    b.model_dump(mode="json") for b in engine.repo.list_bundles(run.run_id)
                ],
            }, int(ExitCode.SUCCESS)
        if sub == "logs":
            events = engine.repo.list_events(after_seq=args.after_seq, aggregate_id=args.run_id)
            return {
                "run_id": args.run_id,
                "events": [e.model_dump(mode="json", by_alias=True) for e in events],
            }, int(ExitCode.SUCCESS)
        if sub == "cancel":
            run = engine.cancel_run(args.run_id, reason=args.reason, actor=actor)
            return run.model_dump(mode="json"), int(ExitCode.SUCCESS)
        if sub in ("drive", "retry"):
            run = engine.drive_run(args.run_id, actor=actor)
            return run.model_dump(mode="json"), int(ExitCode.SUCCESS)
        if sub == "reconcile":
            run = engine.reconcile_run(args.run_id, actor=actor)
            return run.model_dump(mode="json"), int(ExitCode.SUCCESS)
        raise ValidationError(f"Unknown run subcommand: {sub!r}")
    finally:
        engine.repo.close()


def _cmd_status(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    engine, state_dir, _ = build_local_engine(args.state_dir)
    try:
        cfg = load_local_config(state_dir)
        project_id = args.project_id or cfg.get("project_id")
        runs = engine.repo.list_runs(project_id)
        exceptions = engine.repo.list_exceptions(project_id)
        open_excs = [e for e in exceptions if e.state.value == "Open"]
        return {
            "project_id": project_id,
            "run_count": len(runs),
            "open_exception_count": len(open_excs),
            "runs": [
                {
                    "run_id": r.run_id,
                    "plan_id": r.plan_id,
                    "revision_id": r.revision_id,
                    "state": r.state.value,
                    "substate": r.substate,
                    "solo_mode": r.solo_mode,
                    "active_bundle_id": r.active_bundle_id,
                    "budget_usage": r.budget_usage.model_dump(mode="json"),
                }
                for r in runs
            ],
            "open_exceptions": [e.model_dump(mode="json") for e in open_excs],
        }, int(ExitCode.SUCCESS)
    finally:
        engine.repo.close()


def _cmd_accept(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    engine, _, _ = build_local_engine(args.state_dir)
    try:
        actor = _actor_from_args(args)
        bundle = engine.repo.get_bundle(args.bundle_id)
        if bundle is None:
            raise NotFoundError(f"Bundle {args.bundle_id!r} not found")
        decision, run, intent = engine.decide_bundle(
            bundle_id=args.bundle_id,
            expected_digest=args.digest,
            action=DecisionAction.ACCEPT,
            actor=actor,
            reason=args.reason or "",
        )
        return {
            "decision": decision.model_dump(mode="json"),
            "run": run.model_dump(mode="json"),
            "merge_intent": intent.model_dump(mode="json") if intent else None,
        }, int(ExitCode.SUCCESS)
    finally:
        engine.repo.close()


def _cmd_return(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    engine, _, _ = build_local_engine(args.state_dir)
    try:
        actor = _actor_from_args(args)
        decision, run, _ = engine.decide_bundle(
            bundle_id=args.bundle_id,
            expected_digest=args.digest,
            action=DecisionAction.RETURN,
            actor=actor,
            clauses=args.clause,
            actual=args.actual,
            expected=args.expected,
            reason=args.reason,
        )
        return {
            "decision": decision.model_dump(mode="json"),
            "run": run.model_dump(mode="json"),
        }, int(ExitCode.SUCCESS)
    finally:
        engine.repo.close()


def _cmd_exception(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    engine, state_dir, _ = build_local_engine(args.state_dir)
    try:
        cfg = load_local_config(state_dir)
        actor = _actor_from_args(args)
        sub = args.exc_cmd
        if sub == "list":
            excs = engine.repo.list_exceptions(args.project_id or cfg.get("project_id"))
            return {"exceptions": [e.model_dump(mode="json") for e in excs]}, int(ExitCode.SUCCESS)
        if sub == "show":
            exc = engine.repo.get_exception(args.exception_id)
            if exc is None:
                raise NotFoundError(f"Exception {args.exception_id!r} not found")
            return exc.model_dump(mode="json"), int(ExitCode.SUCCESS)
        if sub == "resolve":
            inc = json.loads(args.budget_increment) if args.budget_increment else None
            exc, run = engine.resolve_exception(
                exception_id=args.exception_id,
                actor=actor,
                note=args.note,
                action=args.action,
                budget_increment=inc,
            )
            return {
                "exception": exc.model_dump(mode="json"),
                "run_state": run.state.value,
            }, int(ExitCode.SUCCESS)
        raise ValidationError(f"Unknown exception subcommand: {sub!r}")
    finally:
        engine.repo.close()


def _cmd_harness(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    engine, state_dir, _ = build_local_engine(args.state_dir)
    try:
        cfg = load_local_config(state_dir)
        actor = _actor_from_args(args)
        sub = args.harness_cmd
        if sub == "metrics":
            return engine.compute_harness_metrics(
                project_id=args.project_id or cfg.get("project_id")
            ), int(ExitCode.SUCCESS)
        if sub == "eval-l1":
            report = run_l0_simulation(seed=args.seed, iterations=args.iterations)
            return report.to_dict(), int(ExitCode.SUCCESS if report.passed else ExitCode.INFRA)
        if sub == "propose":
            project_id = args.project_id or cfg.get("project_id")
            if not project_id:
                raise ValidationError("No project initialized; pass --project-id")
            exp = engine.propose_experiment(
                project_id=project_id,
                hypothesis=args.hypothesis,
                baseline_policy=args.baseline,
                candidate_policy=args.candidate,
                stop_condition=args.stop_condition,
                rollback_policy=args.rollback,
                actor=actor,
            )
            return exp.model_dump(mode="json"), int(ExitCode.SUCCESS)
        if sub == "report":
            exp = engine.repo.get_experiment(args.experiment_id)
            if exp is None:
                raise NotFoundError(f"Experiment {args.experiment_id!r} not found")
            return {
                "experiment": exp.model_dump(mode="json"),
                "metrics": engine.compute_harness_metrics(project_id=exp.project_id),
            }, int(ExitCode.SUCCESS)
        if sub == "rollback":
            exp = engine.repo.get_experiment(args.experiment_id)
            if exp is None:
                raise NotFoundError(f"Experiment {args.experiment_id!r} not found")
            updated = exp.model_copy(
                update={"state": "RolledBack", "updated_at": engine.clock.now()}
            )
            engine.repo.save_experiment(updated)
            return updated.model_dump(mode="json"), int(ExitCode.SUCCESS)
        raise ValidationError(f"Unknown harness subcommand: {sub!r}")
    finally:
        engine.repo.close()


def _cmd_sim(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    iterations = 1 if getattr(args, "sim_cmd", None) == "replay" else args.iterations
    report = run_l0_simulation(seed=args.seed, iterations=iterations)
    return report.to_dict(), int(ExitCode.SUCCESS if report.passed else ExitCode.INFRA)


def _cmd_daemon(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    import uvicorn

    from planferry.api.app import create_app

    engine, state_dir, token = build_local_engine(args.state_dir)
    app = create_app(engine, auth_token=token)
    if args.check_only:
        engine.repo.close()
        return {
            "host": args.host,
            "port": args.port,
            "state_dir": str(state_dir),
            "ready": True,
        }, int(ExitCode.SUCCESS)
    uvicorn.run(app, host=args.host, port=args.port)
    return {"stopped": True}, int(ExitCode.SUCCESS)


def _build_common_parent() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON")
    common.add_argument(
        "--state-dir", default=argparse.SUPPRESS, help="Override local state directory"
    )
    common.add_argument("--actor", default=argparse.SUPPRESS, help="Actor ID for audit trail")
    common.add_argument(
        "--role",
        default=argparse.SUPPRESS,
        choices=["engineer", "admin", "solo"],
        help="Actor role",
    )
    return common


def build_parser() -> argparse.ArgumentParser:
    common = _build_common_parent()
    parser = argparse.ArgumentParser(
        prog="planferry",
        description="PlanFerry 0.3 — Plan-driven delivery platform CLI",
        parents=[common],
    )
    parser.set_defaults(json=False, state_dir=None, actor="local-engineer", role="engineer")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = subparsers.add_parser(
        "init", parents=[common], help="Initialize local PlanFerry state"
    )
    p_init.add_argument("--project-id", default=None)
    p_init.add_argument("--name", default=None)
    p_init.add_argument("--repo-path", default=None)
    p_init.add_argument("--adapter", default="local-bare", choices=["local-bare", "github"])
    p_init.add_argument("--default-branch", default="main")
    p_init.set_defaults(handler=_cmd_init)

    # doctor
    p_doc = subparsers.add_parser("doctor", parents=[common], help="Check local environment")
    p_doc.set_defaults(handler=_cmd_doctor)

    # plan
    p_plan = subparsers.add_parser("plan", parents=[common], help="Manage plans & Git-native sync")
    plan_sub = p_plan.add_subparsers(dest="plan_cmd", required=True)

    p_pnew = plan_sub.add_parser("new", parents=[common])
    p_pnew.add_argument("plan_id")
    p_pnew.add_argument("--title", required=True)
    p_pnew.add_argument("--summary", default="")
    p_pnew.add_argument("--project-id", default=None)
    p_pnew.add_argument("--clause-title", default=None)
    p_pnew.add_argument("--clause-desc", default=None)
    p_pnew.add_argument("--target-branch", default="main")
    p_pnew.add_argument("--acceptor", default=None)
    p_pnew.add_argument("--export-path", default=None)

    p_pimp = plan_sub.add_parser("import", parents=[common])
    p_pimp.add_argument("file")
    p_pimp.add_argument("--project-id", default=None)
    p_pimp.add_argument("--if-match", default=None)

    p_pexp = plan_sub.add_parser("export", parents=[common])
    p_pexp.add_argument("plan_id")
    p_pexp.add_argument("file")

    p_pshow = plan_sub.add_parser("show", parents=[common])
    p_pshow.add_argument("plan_id")

    p_plist = plan_sub.add_parser("list", parents=[common])
    p_plist.add_argument("--project-id", default=None)

    p_pdiff = plan_sub.add_parser("diff", parents=[common])
    p_pdiff.add_argument("plan_id")

    p_pfrz = plan_sub.add_parser("freeze", parents=[common])
    p_pfrz.add_argument("plan_id")
    p_pfrz.add_argument("--supersedes", default=None)
    p_plan.set_defaults(handler=_cmd_plan)

    # review
    p_rev = subparsers.add_parser(
        "review", parents=[common], help="Clause-anchored review comments"
    )
    rev_sub = p_rev.add_subparsers(dest="review_cmd", required=True)
    p_rcmt = rev_sub.add_parser("comment", parents=[common])
    p_rcmt.add_argument("plan_id")
    p_rcmt.add_argument("--clause", required=True)
    p_rcmt.add_argument("--body", required=True)
    p_rcmt.add_argument("--blocking", action="store_true")

    p_rres = rev_sub.add_parser("resolve-comment", parents=[common])
    p_rres.add_argument("comment_id")

    p_rlist = rev_sub.add_parser("list", parents=[common])
    p_rlist.add_argument("plan_id")
    p_rev.set_defaults(handler=_cmd_review)

    # approve
    p_app = subparsers.add_parser("approve", parents=[common], help="Approve a frozen revision")
    p_app.add_argument("revision_id")
    p_app.add_argument("--digest", default=None)
    p_app.add_argument("--supersede", default=None)
    p_app.add_argument("--solo", action="store_true")
    p_app.add_argument("--freeze", action="store_true")
    p_app.set_defaults(handler=_cmd_approve)

    # run
    p_run = subparsers.add_parser("run", parents=[common], help="Inspect and control runs")
    run_sub = p_run.add_subparsers(dest="run_cmd", required=True)
    p_rls = run_sub.add_parser("list", parents=[common])
    p_rls.add_argument("--project-id", default=None)
    p_rsh = run_sub.add_parser("show", parents=[common])
    p_rsh.add_argument("run_id")
    p_rlog = run_sub.add_parser("logs", parents=[common])
    p_rlog.add_argument("run_id")
    p_rlog.add_argument("--after-seq", type=int, default=0)
    p_rcan = run_sub.add_parser("cancel", parents=[common])
    p_rcan.add_argument("run_id")
    p_rcan.add_argument("--reason", default="cancelled")
    p_rdrv = run_sub.add_parser("drive", parents=[common])
    p_rdrv.add_argument("run_id")
    p_rret = run_sub.add_parser("retry", parents=[common])
    p_rret.add_argument("run_id")
    p_rrec = run_sub.add_parser("reconcile", parents=[common])
    p_rrec.add_argument("run_id")
    p_run.set_defaults(handler=_cmd_run)

    # status
    p_stat = subparsers.add_parser("status", parents=[common], help="Pipeline status summary")
    p_stat.add_argument("--project-id", default=None)
    p_stat.set_defaults(handler=_cmd_status)

    # accept
    p_acc = subparsers.add_parser("accept", parents=[common], help="Accept an evidence bundle")
    p_acc.add_argument("bundle_id")
    p_acc.add_argument("--digest", required=True)
    p_acc.add_argument("--reason", default="")
    p_acc.set_defaults(handler=_cmd_accept)

    # return
    p_ret = subparsers.add_parser("return", parents=[common], help="Return bundle by clause")
    p_ret.add_argument("bundle_id")
    p_ret.add_argument("--digest", required=True)
    p_ret.add_argument("--clause", action="append", required=True)
    p_ret.add_argument("--actual", required=True)
    p_ret.add_argument("--expected", required=True)
    p_ret.add_argument("--reason", required=True)
    p_ret.set_defaults(handler=_cmd_return)

    # exception
    p_exc = subparsers.add_parser("exception", parents=[common], help="Inspect/resolve exceptions")
    exc_sub = p_exc.add_subparsers(dest="exc_cmd", required=True)
    p_els = exc_sub.add_parser("list", parents=[common])
    p_els.add_argument("--project-id", default=None)
    p_esh = exc_sub.add_parser("show", parents=[common])
    p_esh.add_argument("exception_id")
    p_eres = exc_sub.add_parser("resolve", parents=[common])
    p_eres.add_argument("exception_id")
    p_eres.add_argument("--note", required=True)
    p_eres.add_argument("--action", default="requeue", choices=["requeue", "close"])
    p_eres.add_argument("--budget-increment", default=None)
    p_exc.set_defaults(handler=_cmd_exception)

    # harness
    p_har = subparsers.add_parser("harness", parents=[common], help="Harness metrics & experiments")
    har_sub = p_har.add_subparsers(dest="harness_cmd", required=True)
    p_hmet = har_sub.add_parser("metrics", parents=[common])
    p_hmet.add_argument("--project-id", default=None)
    p_hl1 = har_sub.add_parser("eval-l1", parents=[common])
    p_hl1.add_argument("--seed", type=int, default=42)
    p_hl1.add_argument("--iterations", type=int, default=50)
    p_hprop = har_sub.add_parser("propose", parents=[common])
    p_hprop.add_argument("--project-id", default=None)
    p_hprop.add_argument("--hypothesis", required=True)
    p_hprop.add_argument("--baseline", default="policy-v1")
    p_hprop.add_argument("--candidate", default="policy-v2")
    p_hprop.add_argument("--stop-condition", default="regression_detected")
    p_hprop.add_argument("--rollback", default="policy-v1")
    p_hrep = har_sub.add_parser("report", parents=[common])
    p_hrep.add_argument("experiment_id")
    p_hrb = har_sub.add_parser("rollback", parents=[common])
    p_hrb.add_argument("experiment_id")
    p_har.set_defaults(handler=_cmd_harness)

    # sim (supports `planferry sim --seed 42 --json` as well as `sim run` and `sim replay`)
    p_sim = subparsers.add_parser("sim", parents=[common], help="Run L0 deterministic simulation")
    p_sim.add_argument("--seed", type=int, default=42)
    p_sim.add_argument("--iterations", type=int, default=100)
    sim_sub = p_sim.add_subparsers(dest="sim_cmd", required=False)
    p_srun = sim_sub.add_parser("run", parents=[common])
    p_srun.add_argument("--seed", type=int, default=argparse.SUPPRESS)
    p_srun.add_argument("--iterations", type=int, default=argparse.SUPPRESS)
    p_srep = sim_sub.add_parser("replay", parents=[common])
    p_srep.add_argument("--seed", type=int, default=argparse.SUPPRESS)
    p_sim.set_defaults(handler=_cmd_sim)

    # daemon
    p_dae = subparsers.add_parser(
        "daemon", parents=[common], help="Run local FastAPI control plane"
    )
    p_dae.add_argument("--host", default="127.0.0.1")
    p_dae.add_argument("--port", type=int, default=8787)
    p_dae.add_argument("--check-only", action="store_true")
    p_dae.set_defaults(handler=_cmd_daemon)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 0 if code == 0 else int(ExitCode.VALIDATION)

    try:
        payload, code = args.handler(args)
        _emit_output(payload, as_json=bool(args.json))
        return code
    except PlanFerryError as exc:
        _emit_output(exc.to_dict(), as_json=bool(args.json))
        return int(exc.exit_code)
    except Exception as exc:
        err = {"error": "unexpected_error", "message": str(exc), "exit_code": int(ExitCode.INFRA)}
        _emit_output(err, as_json=bool(args.json))
        return int(ExitCode.INFRA)


if __name__ == "__main__":
    raise SystemExit(main())
