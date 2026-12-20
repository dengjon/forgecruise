"""ForgeCruise 0.5 CLI first-class entry point.

Command surface (docs/architecture.md):
  init / doctor / plan / review / approve / run / status /
  accept / return / exception / harness / sim (+ daemon)

Supports `--json` machine-readable output and deterministic exit codes:
  0 success, 2 validation, 3 conflict (412/409), 4 forbidden/gate, 5 infra, 6 budget fuse.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx

from forgecruise import __version__
from forgecruise.api.auth import enroll, verifier
from forgecruise.errors import (
    ExitCode,
    ForbiddenError,
    ForgeCruiseError,
    InfraError,
    ValidationError,
)
from forgecruise.models import Clause, PlanDraft
from forgecruise.runtime import (
    build_local_engine,
    database_path,
    exclusive,
    lifespan,
    load_local_config,
    resolve_state_dir,
    save_local_config,
    save_secret,
)
from forgecruise.sim.runner import run_l0_simulation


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

    if state_dir.is_relative_to(Path(repo_path)):
        raise ValidationError("Keep runtime state outside the repository")
    if not Path(repo_path).is_dir():
        raise ValidationError("Repository does not exist")
    if args.adapter not in ("simulation", "local-bare") and args.provider == "offline":
        raise ValidationError("Synthetic delivery is restricted to offline repositories")
    if args.adapter == "simulation" and args.provider != "offline":
        raise ValidationError("Simulation does not use real agents")
    with exclusive(state_dir):
        if (state_dir / "config.json").exists() or database_path(state_dir).exists():
            raise ValidationError("Instance already exists")
        engine = build_local_engine(state_dir, initialize=True)
        try:
            engine.create_project(
                project_id=project_id,
                name=project_name,
                repo_path=repo_path,
                vcs_adapter=args.adapter,
                default_branch=args.default_branch,
                solo_mode_allowed=args.allow_solo,
            )
            token = enroll(engine, args.admin, args.git_identity or args.admin, "admin")
            save_secret(state_dir / "admin.token", token)
            cfg = dict(
                project_id=project_id,
                repo_path=repo_path,
                adapter=args.adapter,
                provider=args.provider,
                default_branch=args.default_branch,
            )
            save_local_config(state_dir, cfg)
            return {
                **cfg,
                "initialized": True,
                "state_dir": state_dir,
                "credential_file": state_dir / "admin.token",
                "schema_version": engine.repo.schema_version(),
            }, 0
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
            "ok": database_path(state_dir).exists(),
            "state_dir": str(state_dir),
            "initialized_project": cfg.get("project_id"),
            "advice": "" if database_path(state_dir).exists() else "Run 'forgecruise init'",
        },
    }
    required_ok = py_ok and git_ok and hooks_isolation_ok
    if cfg and cfg.get("adapter") != "simulation":
        from forgecruise.execution import build_execution
        from forgecruise.models import Project

        project = Project(
            project_id=cfg["project_id"], name=cfg["project_id"], repo_path=cfg["repo_path"]
        )
        try:
            checks["docker"] = {
                "ok": True,
                **build_execution(project, state_dir, cfg.get("provider", "offline"))[
                    0
                ].preflight(),
            }
        except (OSError, ForgeCruiseError) as exc:
            required_ok = False
            checks["docker"] = {"ok": False, "advice": str(exc)}
    result = {
        "version": __version__,
        "healthy": required_ok,
        "adapter": cfg.get("adapter"),
        "checks": checks,
    }
    return result, int(ExitCode.SUCCESS if required_ok else ExitCode.INFRA)


def _connect(state):
    credential = os.getenv("FORGECRUISE_TOKEN")
    if not credential:
        file = Path(os.environ.get("FORGECRUISE_TOKEN_FILE", state / "admin.token"))
        if file.stat().st_mode & 0o077:
            raise ForbiddenError("Credential file must be 0600")
        credential = file.read_text().strip()
    port = int(os.getenv("FORGECRUISE_PORT", "8787"))
    return httpx.Client(
        base_url=f"http://127.0.0.1:{port}",
        headers={"Authorization": f"Bearer {credential}"},
        trust_env=False,
        timeout=900,
    )


def _cmd_client(args):
    with _connect(resolve_state_dir(args.state_dir)) as client:

        def fetch(path, body=None, match="*", method=None):
            headers = {}
            if body is not None or method:
                headers = {"Idempotency-Key": uuid.uuid4().hex, "If-Match": str(match)}
            response = client.request(
                method or ("POST" if body is not None else "GET"),
                "/v1/" + path,
                json=body,
                headers=headers,
            )
            data = response.json()
            if response.is_error:
                raise ForgeCruiseError(
                    data.get("message", str(data.get("detail", "Invalid request"))),
                    error_code=data.get("error", "validation_error"),
                    details=data.get("details", {}),
                    exit_code=ExitCode(data.get("exit_code", 2)),
                )
            return data

        identity = fetch("me")
        if args.actor and args.actor != identity["actor_id"]:
            raise ForbiddenError("Select the matching credential")
        project = identity["project_id"]
        if getattr(args, "project_id", None) not in (project, None):
            raise ForbiddenError("Wrong project")
        cmd = args.command
        if cmd == "member":
            if args.operation == "list":
                return fetch("members"), 0
            if not args.name:
                raise ValidationError("Member name required")
            if args.operation == "revoke":
                return fetch("members/" + args.name, method="DELETE"), 0
            if not args.output or not args.git_identity:
                raise ValidationError("--output and --git-identity required")
            secret = secrets.token_urlsafe(40)
            save_secret(Path(args.output), secret)
            return fetch(
                "members",
                dict(
                    actor_id=args.name,
                    git_identity=args.git_identity,
                    role=args.member_role,
                    verifier=verifier(secret),
                    rotate=args.operation == "rotate",
                ),
            ), 0
        if cmd == "plan":
            sub = args.plan_cmd
            if sub == "list":
                return fetch("plans"), 0
            if sub == "import":
                path = "plans/" + Path(args.file).stem
                from forgecruise.git_native import import_plan_file

                return fetch(
                    path + "/sync",
                    dict(path=args.file, direction="import", project_id=project),
                    args.if_match or import_plan_file(args.file)[2] or "*",
                ), 0
            path = "plans/" + args.plan_id
            if sub == "new":
                draft = PlanDraft(
                    title=args.title,
                    summary=args.summary,
                    clauses=[
                        Clause(
                            clause_id="C1",
                            title=args.clause_title or args.title,
                            description=args.clause_desc or "",
                        )
                    ],
                    target_branch=args.target_branch,
                    designated_acceptor=args.acceptor,
                )
                plan = fetch(
                    "plans",
                    dict(
                        project_id=project,
                        plan_id=args.plan_id,
                        draft=draft.model_dump(mode="json"),
                    ),
                )
                if args.export_path:
                    fetch(
                        path + "/sync",
                        dict(path=args.export_path, direction="export"),
                        plan["etag"],
                    )
                return plan, 0
            plan = fetch(path)
            if sub == "export":
                return fetch(
                    path + "/sync", dict(path=args.file, direction="export"), plan["etag"]
                ), 0
            if sub == "freeze":
                return fetch(
                    path + "/revisions", dict(supersedes_revision_id=args.supersedes), plan["etag"]
                ), 0
            revs = fetch(path + "/revisions")
            if sub == "diff":
                last = revs[-1] if revs else {}
                return {
                    k: {"old": last.get(k), "new": v}
                    for k, v in plan["draft"].items()
                    if last.get(k) != v
                }, 0
            return {"plan": plan, "revisions": revs}, 0
        if cmd == "review":
            if args.review_cmd == "resolve-comment":
                path = "comments/" + args.comment_id
                return fetch(path + "/resolve", {}, fetch(path)["clause_digest"]), 0
            path = "plans/" + args.plan_id
            if args.review_cmd == "list":
                return fetch(path + "/comments"), 0
            return fetch(
                path + "/comments",
                dict(clause_id=args.clause, blocking=args.blocking, body=args.body),
                fetch(path)["etag"],
            ), 0
        if cmd == "approve":
            if args.freeze:
                path = "plans/" + args.revision_id
                rev = fetch(
                    path + "/revisions",
                    dict(supersedes_revision_id=args.supersede),
                    fetch(path)["etag"],
                )
            else:
                rev = fetch("revisions/" + args.revision_id)
            digest = args.digest or rev["content_digest"]
            path = "revisions/" + rev["revision_id"]
            if args.grant_paths:
                return fetch(path + "/paths", dict(paths=args.grant_paths), digest), 0
            return fetch(
                path + "/approve",
                dict(
                    expected_digest=digest,
                    solo_mode=args.solo,
                    supersedes_revision_id=args.supersede,
                ),
                digest,
            ), 0
        if cmd == "status":

            def status():
                runs = fetch("runs")
                active = [e for e in fetch("exceptions") if e["state"] == "Open"]
                return dict(
                    project_id=project,
                    runs=runs,
                    run_count=len(runs),
                    open_exceptions=active,
                    open_exception_count=len(active),
                )

            if not args.watch:
                return status(), 0
            print(json.dumps(status()), flush=True)
            with client.stream("GET", "/v1/events?follow=true", timeout=None) as stream:
                stream.raise_for_status()
                for line in stream.iter_lines():
                    if line.startswith("data:"):
                        print(json.dumps(status()), flush=True)
            return status(), 0
        if cmd == "run":
            sub = args.run_cmd
            if sub == "list":
                return fetch("runs"), 0
            path = "runs/" + args.run_id
            if sub == "logs":
                if not args.follow:
                    return fetch(path + f"/logs?after_seq={args.after_seq}"), 0
                with client.stream(
                    "GET",
                    "/v1/events",
                    params=dict(follow="true", runId=args.run_id, lastEventId=args.after_seq),
                    timeout=None,
                ) as stream:
                    stream.raise_for_status()
                    for line in stream.iter_lines():
                        if line.startswith("data:"):
                            print(line[5:].strip(), flush=True)
                return {}, 0
            info = fetch(path)
            if sub == "show":
                return info, 0
            result = fetch(
                path + "/" + sub, {"reason": getattr(args, "reason", "")}, info["run"]["version"]
            )
            if result["state"] == "Blocked":
                return result, 6 if result["substate"] == "budget_exhausted" else 4
            return result, 0
        if cmd in ("accept", "return"):
            body = dict(action=cmd, digest=args.digest, reason=args.reason)
            if cmd == "return":
                body.update(clauses=args.clause, actual=args.actual, expected=args.expected)
            return fetch("bundles/" + args.bundle_id + "/decisions", body, args.digest), 0
        if cmd == "exception":
            if args.exc_cmd == "list":
                return fetch("exceptions"), 0
            path = "exceptions/" + args.exception_id
            if args.exc_cmd == "show":
                return fetch(path), 0
            return fetch(
                path + "/resolve",
                dict(
                    note=args.note,
                    action=args.action,
                    budget_increment=json.loads(args.budget_increment or "null"),
                ),
                args.exception_id,
            ), 0
        if cmd == "harness":
            if args.harness_cmd == "metrics":
                return fetch("harness/metrics"), 0
            if args.harness_cmd == "propose":
                return fetch(
                    "experiments",
                    dict(
                        project_id=project,
                        hypothesis=args.hypothesis,
                        baseline_policy=args.baseline,
                        candidate_policy=args.candidate,
                        stop_condition=args.stop_condition,
                        rollback_policy=args.rollback,
                    ),
                ), 0
            path = "experiments/" + args.experiment_id
            if args.harness_cmd == "report":
                return fetch(path + "/report"), 0
            return fetch(path + "/" + args.harness_cmd, {"seed": getattr(args, "seed", 42)}), 0
        raise ValidationError("Unsupported command")


def _cmd_sim(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.sim_cmd == "l1":
        from forgecruise.l1 import run_l1

        report = run_l1(args.seed)
        return report, 0 if report["passed"] else 5
    iterations = 1 if getattr(args, "sim_cmd", None) == "replay" else args.iterations
    report = run_l0_simulation(
        seed=args.seed, iterations=iterations, replay=args.sim_cmd == "replay"
    )
    return report.to_dict(), int(ExitCode.SUCCESS if report.passed else ExitCode.INFRA)


def _cmd_provider(args):
    state = resolve_state_dir(args.state_dir)
    with exclusive(state):
        cfg = load_local_config(state)
        if not cfg or cfg.get("adapter") == "simulation" or (state / "paused").exists():
            raise ValidationError("Expected an active non-simulation instance")
        engine = build_local_engine(state)
        try:
            from forgecruise.execution import build_execution

            if engine.repo.execute("SELECT 1 FROM outstanding_usage"):
                raise InfraError("Reconcile all reservations first")
            project = engine.repo.get_project(cfg["project_id"])
            if args.name == "offline" and project.vcs_adapter != "local-bare":
                raise ForbiddenError("Synthetic delivery requires local-bare")
            agent, _ = build_execution(project, state, args.name)
            agent.preflight()
            cfg["provider"] = args.name
            save_local_config(state, cfg)
            engine._emit(
                event_type="ProviderChanged",
                actor="operator",
                aggregate_id=project.project_id,
                project_id=project.project_id,
                data={"provider": args.name},
            )
            return {"provider": args.name}, 0
        finally:
            engine.repo.close()


def _cmd_daemon(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    import uvicorn

    from forgecruise.api.app import create_app

    if args.host != "127.0.0.1":
        raise ValidationError("Only loopback binding is supported")
    state = resolve_state_dir(args.state_dir)
    with exclusive(state):
        engine = build_local_engine(state)
        try:
            if not engine.repo.execute("SELECT 1 FROM members WHERE role='admin'"):
                raise InfraError("No enrolled admin")
            app = create_app(engine, paused=(state / "paused").exists(), lifespan=lifespan)
            if args.check_only:
                return {"ready": True, "state_dir": state}, 0
            if hasattr(engine.agent, "cleanup_orphans") and not app.state.paused:
                engine.agent.cleanup_orphans()
            uvicorn.run(app, host=args.host, port=args.port)
            return {"stopped": True}, 0
        finally:
            engine.repo.close()


def _build_common_parent() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON")
    common.add_argument(
        "--state-dir", default=argparse.SUPPRESS, help="Override local state directory"
    )
    common.add_argument("--actor", default=argparse.SUPPRESS, help="Actor ID for audit trail")
    return common


def build_parser() -> argparse.ArgumentParser:
    common = _build_common_parent()
    parser = argparse.ArgumentParser(
        prog="forgecruise",
        description="ForgeCruise 0.5 — Automate software development from design through merge",
        parents=[common],
    )
    parser.set_defaults(json=False, state_dir=None, actor=None)
    subparsers = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = subparsers.add_parser(
        "init", parents=[common], help="Initialize local ForgeCruise state"
    )
    p_init.add_argument("--project-id", default=None)
    p_init.add_argument("--name", default=None)
    p_init.add_argument("--repo-path", default=None)
    p_init.add_argument(
        "--adapter",
        default="local-bare",
        choices=["local-bare", "github", "gitlab", "bitbucket-cloud", "bitbucket-dc", "simulation"],
    )
    p_init.add_argument("--default-branch", default="main")
    p_init.add_argument("--admin", default="admin")
    p_init.add_argument("--git-identity")
    p_init.add_argument(
        "--provider", choices=["offline", "codex", "antigravity"], default="offline"
    )
    p_init.add_argument("--allow-solo", action="store_true")
    member = subparsers.add_parser("member", parents=[common])
    member.add_argument("operation", choices=["issue", "rotate", "revoke", "list"])
    member.add_argument("name", nargs="?")
    member.add_argument("--git-identity")
    member.add_argument("--output")
    member.add_argument("--member-role", choices=["admin", "engineer"], default="engineer")
    member.set_defaults(handler=_cmd_client)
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
    p_plan.set_defaults(handler=_cmd_client)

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
    p_rev.set_defaults(handler=_cmd_client)

    # approve
    p_app = subparsers.add_parser("approve", parents=[common], help="Approve a frozen revision")
    p_app.add_argument("revision_id")
    p_app.add_argument("--digest", default=None)
    p_app.add_argument("--supersede", default=None)
    p_app.add_argument("--solo", action="store_true")
    p_app.add_argument("--freeze", action="store_true")
    p_app.add_argument("--grant-paths", nargs="+")
    p_app.set_defaults(handler=_cmd_client)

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
    p_rlog.add_argument("--follow", action="store_true")
    p_run.set_defaults(handler=_cmd_client)

    # status
    p_stat = subparsers.add_parser("status", parents=[common], help="Pipeline status summary")
    p_stat.add_argument("--project-id", default=None)
    p_stat.add_argument("--watch", action="store_true")
    p_stat.set_defaults(handler=_cmd_client)

    # accept
    p_acc = subparsers.add_parser("accept", parents=[common], help="Accept an evidence bundle")
    p_acc.add_argument("bundle_id")
    p_acc.add_argument("--digest", required=True)
    p_acc.add_argument("--reason", default="")
    p_acc.set_defaults(handler=_cmd_client)

    # return
    p_ret = subparsers.add_parser("return", parents=[common], help="Return bundle by clause")
    p_ret.add_argument("bundle_id")
    p_ret.add_argument("--digest", required=True)
    p_ret.add_argument("--clause", action="append", required=True)
    p_ret.add_argument("--actual", required=True)
    p_ret.add_argument("--expected", required=True)
    p_ret.add_argument("--reason", required=True)
    p_ret.set_defaults(handler=_cmd_client)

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
    p_exc.set_defaults(handler=_cmd_client)

    # harness
    p_har = subparsers.add_parser("harness", parents=[common], help="Harness metrics & experiments")
    har_sub = p_har.add_subparsers(dest="harness_cmd", required=True)
    p_hmet = har_sub.add_parser("metrics", parents=[common])
    p_hmet.add_argument("--project-id", default=None)
    p_hl1 = har_sub.add_parser("eval-l1", parents=[common])
    p_hl1.add_argument("--seed", type=int, default=42)
    p_hl1.add_argument("experiment_id")
    har_sub.add_parser("evaluate", parents=[common]).add_argument("experiment_id")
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
    p_har.set_defaults(handler=_cmd_client)

    # sim (supports `forgecruise sim --seed 42 --json` as well as `sim run` and `sim replay`)
    p_sim = subparsers.add_parser("sim", parents=[common], help="Run L0 deterministic simulation")
    p_sim.add_argument("--seed", type=int, default=42)
    p_sim.add_argument("--iterations", type=int, default=100)
    sim_sub = p_sim.add_subparsers(dest="sim_cmd", required=False)
    p_srun = sim_sub.add_parser("run", parents=[common])
    p_srun.add_argument("--seed", type=int, default=argparse.SUPPRESS)
    p_srun.add_argument("--iterations", type=int, default=argparse.SUPPRESS)
    p_srep = sim_sub.add_parser("replay", parents=[common])
    p_srep.add_argument("--seed", type=int, default=argparse.SUPPRESS)
    sim_sub.add_parser("l1", parents=[common]).add_argument("--seed", type=int, default=42)
    p_sim.set_defaults(handler=_cmd_sim)

    # daemon
    p_dae = subparsers.add_parser(
        "daemon", parents=[common], help="Run local FastAPI control plane"
    )
    p_dae.add_argument("--host", default="127.0.0.1")
    p_dae.add_argument("--port", type=int, default=8787)
    p_dae.add_argument("--check-only", action="store_true")
    p_dae.set_defaults(handler=_cmd_daemon)

    from forgecruise.operations import add_commands

    add_commands(subparsers, common)
    switch = subparsers.add_parser(
        "provider", parents=[common], help="Select the agent for pending work while stopped"
    )
    switch.add_argument("name", choices=["offline", "codex", "antigravity"])
    switch.set_defaults(handler=_cmd_provider)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        if exc.code and "--json" in (sys.argv if argv is None else argv):
            _emit_output(ValidationError("Invalid arguments").to_dict(), as_json=True)
        code = exc.code if isinstance(exc.code, int) else 2
        return 0 if code == 0 else int(ExitCode.VALIDATION)

    try:
        payload, code = args.handler(args)
        _emit_output(payload, as_json=bool(args.json))
        return code
    except ForgeCruiseError as exc:
        _emit_output(exc.to_dict(), as_json=bool(args.json))
        return int(exc.exit_code)
    except (ValueError, KeyError) as exc:
        _emit_output(ValidationError(str(exc)).to_dict(), as_json=bool(args.json))
        return 2
    except Exception as exc:
        err = {"error": "unexpected_error", "message": str(exc), "exit_code": int(ExitCode.INFRA)}
        _emit_output(err, as_json=bool(args.json))
        return int(ExitCode.INFRA)


if __name__ == "__main__":
    raise SystemExit(main())
