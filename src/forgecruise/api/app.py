"""FastAPI local control plane (/v1 HTTP + SSE with Last-Event-ID resume)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from forgecruise import __version__
from forgecruise.api.auth import admin, enroll, parse_actor
from forgecruise.api.commands import commands
from forgecruise.engine import ForgeCruiseEngine
from forgecruise.errors import (
    ForbiddenError,
    ForgeCruiseError,
    InfraError,
    NotFoundError,
    ValidationError,
)
from forgecruise.health import health, progress
from forgecruise.models import (
    Actor,
    DecisionAction,
    PlanDraft,
)


class CreatePlanRequest(BaseModel):
    project_id: str
    plan_id: str
    draft: PlanDraft


class UpdateDraftRequest(BaseModel):
    draft: PlanDraft


class SyncPlanRequest(BaseModel):
    direction: str  # import | export
    path: str
    project_id: str | None = None


class AddCommentRequest(BaseModel):
    clause_id: str
    body: str
    blocking: bool = False


class CreateRevisionRequest(BaseModel):
    supersedes_revision_id: str | None = None


class ApproveRevisionRequest(BaseModel):
    expected_digest: str
    solo_mode: bool = False
    supersedes_revision_id: str | None = None


class CancelRunRequest(BaseModel):
    reason: str = "cancelled_by_user"


class BundleDecisionRequest(BaseModel):
    digest: str
    action: DecisionAction
    clauses: list[str] = Field(default_factory=list)
    actual: str = ""
    expected: str = ""
    reason: str = ""


class ResolveExceptionRequest(BaseModel):
    note: str
    action: str = "requeue"  # requeue | close
    budget_increment: dict[str, Any] | None = None


class ProposeExperimentRequest(BaseModel):
    project_id: str
    hypothesis: str
    baseline_policy: str
    candidate_policy: str
    stop_condition: str
    rollback_policy: str


def create_app(
    engine: ForgeCruiseEngine,
    *,
    paused: bool = False,
    lifespan=None,
) -> FastAPI:
    """Create the ForgeCruise local FastAPI control plane."""
    app = FastAPI(title="ForgeCruise Control Plane", version=__version__, lifespan=lifespan)
    app.state.engine = engine
    app.state.paused = paused
    app.router.route_class = commands(engine)
    require_auth = parse_actor

    @app.exception_handler(OSError)
    async def infra_error(request, exc):
        return JSONResponse(
            status_code=502, content=InfraError("Infrastructure unavailable").to_dict()
        )

    @app.get("/v1/me")
    def me(actor: Actor = Depends(parse_actor)):
        return {
            **actor.model_dump(mode="json"),
            "project_id": engine.repo.list_projects()[0].project_id,
        }

    @app.get("/v1/members")
    def members(actor: Actor = Depends(admin)):
        return [
            dict(row)
            for row in engine.repo.execute("SELECT actor_id,git_identity,role,issued FROM members")
        ]

    @app.post("/v1/members")
    def issue(req: dict, actor: Actor = Depends(admin)):
        # The client generates the one-time credential. Only its verifier crosses this boundary.
        import re

        digest = req.get("verifier", "")
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValidationError("Invalid credential verifier")
        enroll(
            engine,
            req.get("actor_id", ""),
            req.get("git_identity", ""),
            req.get("role", "engineer"),
            rotate=req.get("rotate", False),
            by=actor.actor_id,
            prehashed=digest,
        )
        return {"actor_id": req["actor_id"]}

    @app.delete("/v1/members/{member}")
    def revoke(member: str, actor: Actor = Depends(admin)):
        if member == actor.actor_id:
            raise ForbiddenError("Cannot revoke your own identity")
        engine.repo.execute(
            "UPDATE members SET verifier=? WHERE actor_id=?", ("revoked:" + member, member)
        )
        engine._emit(
            event_type="MemberRevoked",
            project_id=engine.repo.list_projects()[0].project_id,
            aggregate_id=member,
            actor=actor.actor_id,
        )
        return {"revoked": member}

    @app.post("/v1/revisions/{revision_id}/paths")
    def paths(revision_id: str, req: dict, actor: Actor = Depends(admin)):
        return engine.grant_paths(revision_id, req.get("paths"), actor)

    @app.get("/v1/comments/{comment_id}", dependencies=[Depends(require_auth)])
    def comment(comment_id: str):
        return engine.repo.get_comment(comment_id)

    @app.get("/v1/revisions/{revision_id}", dependencies=[Depends(require_auth)])
    def revision(revision_id: str):
        rev = engine.repo.get_revision(revision_id)
        if not rev:
            raise NotFoundError("Missing revision")
        return rev

    @app.get("/v1/artifacts/{digest}", dependencies=[Depends(require_auth)])
    def artifact(digest: str):
        if not any(i.object_digest == digest for b in engine.repo.list_bundles() for i in b.items):
            raise NotFoundError("Not referenced by a bundle")
        return PlainTextResponse(
            engine.object_store.get(digest), headers={"X-Content-Type-Options": "nosniff"}
        )

    @app.exception_handler(ForgeCruiseError)
    async def handle_forgecruise_error(_request: Request, exc: ForgeCruiseError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=exc.to_dict())

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {
            **health(engine, paused, lifespan is not None),
            "version": __version__,
            "schema_version": engine.repo.schema_version(),
        }

    # -- Projects & Capabilities --

    @app.get("/v1/projects", dependencies=[Depends(require_auth)])
    def list_projects() -> list[dict[str, Any]]:
        return [p.model_dump(mode="json") for p in engine.repo.list_projects()]

    @app.get("/v1/projects/{project_id}/capabilities", dependencies=[Depends(require_auth)])
    def get_capabilities(
        project_id: str,
        branch: str | None = Query(default=None),
    ) -> dict[str, Any]:
        project = engine.repo.get_project(project_id)
        if project is None:
            raise NotFoundError(f"Project {project_id!r} not found")
        target = branch or project.default_branch
        return engine.vcs.capabilities(project, target).model_dump(mode="json")

    # -- Plans, Drafts, Git-native Sync, Comments, Revisions, Approval --

    @app.get("/v1/plans", dependencies=[Depends(require_auth)])
    def list_plans(project_id: str | None = Query(default=None)) -> list[dict[str, Any]]:
        return [p.model_dump(mode="json") for p in engine.repo.list_plans(project_id)]

    @app.get("/v1/plans/{plan_id}", dependencies=[Depends(require_auth)])
    def get_plan(plan_id: str) -> dict[str, Any]:
        plan = engine.repo.get_plan(plan_id)
        if plan is None:
            raise NotFoundError(f"Plan {plan_id!r} not found")
        return plan.model_dump(mode="json")

    @app.post("/v1/plans", dependencies=[Depends(require_auth)])
    def create_plan(
        req: CreatePlanRequest,
        actor: Actor = Depends(parse_actor),
    ) -> JSONResponse:
        return JSONResponse(
            status_code=201,
            content=engine.create_plan(
                project_id=req.project_id, plan_id=req.plan_id, draft=req.draft, actor=actor
            ).model_dump(mode="json"),
        )

    @app.patch("/v1/plans/{plan_id}/draft", dependencies=[Depends(require_auth)])
    def update_plan_draft(
        plan_id: str,
        req: UpdateDraftRequest,
        actor: Actor = Depends(parse_actor),
        if_match: str | None = Header(default=None, alias="If-Match"),
    ) -> JSONResponse:
        if not if_match:
            raise ValidationError("PATCH /v1/plans/{id}/draft requires 'If-Match' header")
        existing = engine.repo.get_plan(plan_id)
        if existing is None:
            raise NotFoundError(f"Plan {plan_id!r} not found")
        return JSONResponse(
            status_code=200,
            content=engine.update_draft(
                plan_id=plan_id, draft=req.draft, expected_etag=if_match, actor=actor
            ).model_dump(mode="json"),
        )

    @app.post("/v1/plans/{plan_id}/sync", dependencies=[Depends(require_auth)])
    def sync_plan(
        plan_id: str,
        req: SyncPlanRequest,
        actor: Actor = Depends(parse_actor),
        if_match: str | None = Header(default=None, alias="If-Match"),
    ) -> dict[str, Any]:
        if Path(req.path).stem != plan_id:
            raise ValidationError("Path does not match plan")
        if req.direction == "export":
            plan, written = engine.export_git_plan(plan_id=plan_id, file_path=req.path)
            return {
                "direction": "export",
                "plan_id": plan.plan_id,
                "etag": plan.etag,
                "path": str(written),
                "digest": plan.draft.content_digest(),
            }
        if req.direction == "import":
            existing = engine.repo.get_plan(plan_id)
            project_id = req.project_id or (existing.project_id if existing else None)
            if not project_id:
                raise ValidationError("project_id is required when importing a new plan")
            plan = engine.import_git_plan(
                project_id=project_id,
                file_path=req.path,
                actor=actor,
                expected_etag=if_match,
            )
            return {
                "direction": "import",
                "plan_id": plan.plan_id,
                "etag": plan.etag,
                "version": plan.version,
                "digest": plan.draft.content_digest(),
            }
        raise ValidationError(f"Unsupported sync direction: {req.direction!r}")

    @app.get("/v1/plans/{plan_id}/comments", dependencies=[Depends(require_auth)])
    def list_comments(plan_id: str) -> list[dict[str, Any]]:
        return [c.model_dump(mode="json") for c in engine.repo.list_comments(plan_id)]

    @app.post("/v1/plans/{plan_id}/comments", dependencies=[Depends(require_auth)])
    def add_comment(
        plan_id: str,
        req: AddCommentRequest,
        actor: Actor = Depends(parse_actor),
    ) -> JSONResponse:
        comment = engine.add_comment(
            plan_id=plan_id,
            clause_id=req.clause_id,
            body=req.body,
            blocking=req.blocking,
            actor=actor,
        )
        return JSONResponse(status_code=201, content=comment.model_dump(mode="json"))

    @app.post("/v1/comments/{comment_id}/resolve", dependencies=[Depends(require_auth)])
    def resolve_comment(
        comment_id: str,
        actor: Actor = Depends(parse_actor),
    ) -> dict[str, Any]:
        return engine.resolve_comment(comment_id=comment_id, actor=actor).model_dump(mode="json")

    @app.get("/v1/plans/{plan_id}/revisions", dependencies=[Depends(require_auth)])
    def list_revisions(plan_id: str) -> list[dict[str, Any]]:
        return [r.model_dump(mode="json") for r in engine.repo.list_revisions(plan_id)]

    @app.post("/v1/plans/{plan_id}/revisions", dependencies=[Depends(require_auth)])
    def create_revision(
        plan_id: str,
        req: CreateRevisionRequest | None = None,
        actor: Actor = Depends(parse_actor),
    ) -> JSONResponse:
        plan = engine.repo.get_plan(plan_id)
        if plan is None:
            raise NotFoundError(f"Plan {plan_id!r} not found")
        return JSONResponse(
            status_code=201,
            content=engine.create_revision(
                plan_id=plan_id,
                actor=actor,
                supersedes_revision_id=req.supersedes_revision_id if req else None,
            ).model_dump(mode="json"),
        )

    @app.post("/v1/revisions/{revision_id}/approve", dependencies=[Depends(require_auth)])
    def approve_revision(
        revision_id: str,
        req: ApproveRevisionRequest,
        actor: Actor = Depends(parse_actor),
    ) -> JSONResponse:
        rev = engine.repo.get_revision(revision_id)
        if rev is None:
            raise NotFoundError(f"Revision {revision_id!r} not found")

        def _do() -> dict[str, Any]:
            approval, run, affected = engine.approve_revision(
                revision_id=revision_id,
                expected_digest=req.expected_digest,
                actor=actor,
                solo_mode=req.solo_mode,
                supersedes_revision_id=req.supersedes_revision_id,
            )
            return {
                "revisionId": revision_id,
                "approvalId": approval.approval_id,
                "run": run.model_dump(mode="json"),
                "runId": run.run_id,
                "state": run.state.value,
                "solo_mode": approval.solo_mode,
                "affectedDownstream": affected,
            }

        return JSONResponse(status_code=200, content=_do())

    # -- Runs & Logs --

    @app.get("/v1/runs", dependencies=[Depends(require_auth)])
    def list_runs(project_id: str | None = Query(default=None)) -> list[dict[str, Any]]:
        return [
            {**r.model_dump(mode="json"), "progress": progress(r, engine.clock.now())}
            for r in engine.repo.list_runs(project_id)
        ]

    @app.get("/v1/runs/{run_id}", dependencies=[Depends(require_auth)])
    def get_run(run_id: str) -> dict[str, Any]:
        run = engine.repo.get_run(run_id)
        if run is None:
            raise NotFoundError(f"Run {run_id!r} not found")
        graph = engine.repo.get_task_graph(run_id)
        attempts = engine.repo.list_attempts(run_id)
        exceptions = engine.repo.list_exceptions(run_id=run_id)
        return {
            "run": run.model_dump(mode="json"),
            "progress": progress(run, engine.clock.now()),
            "bundles": [b.model_dump(mode="json") for b in engine.repo.list_bundles(run_id)],
            "task_graph": graph.model_dump(mode="json") if graph else None,
            "attempts": [a.model_dump(mode="json") for a in attempts],
            "exceptions": [e.model_dump(mode="json") for e in exceptions],
        }

    @app.get("/v1/runs/{run_id}/logs", dependencies=[Depends(require_auth)])
    def get_run_logs(
        run_id: str,
        after_seq: int = Query(default=0),
        limit: int = Query(default=200),
    ) -> dict[str, Any]:
        run = engine.repo.get_run(run_id)
        if run is None:
            raise NotFoundError(f"Run {run_id!r} not found")
        events = engine.repo.list_events(after_seq=after_seq, aggregate_id=run_id, limit=limit)
        attempts = [
            {
                "attempt_id": a.attempt_id,
                "node_id": a.node_id,
                "state": a.state.value,
                "inspect": engine.agent.inspect(a.attempt_id),
            }
            for a in engine.repo.list_attempts(run_id)
        ]
        return {
            "run_id": run_id,
            "events": [e.model_dump(mode="json", by_alias=True) for e in events],
            "attempts": attempts,
        }

    @app.post("/v1/runs/{run_id}/retry", dependencies=[Depends(require_auth)])
    @app.post("/v1/runs/{run_id}/drive", dependencies=[Depends(require_auth)])
    def drive_run(run_id: str, actor: Actor = Depends(parse_actor)) -> dict[str, Any]:
        return engine.drive_run(run_id, actor=actor).model_dump(mode="json")

    @app.post("/v1/runs/{run_id}/reconcile", dependencies=[Depends(require_auth)])
    def reconcile_run(run_id: str, actor: Actor = Depends(parse_actor)) -> dict[str, Any]:
        return engine.reconcile_run(run_id, actor=actor).model_dump(mode="json")

    @app.post("/v1/runs/{run_id}/cancel", dependencies=[Depends(require_auth)])
    def cancel_run(
        run_id: str,
        req: CancelRunRequest,
        actor: Actor = Depends(parse_actor),
    ) -> dict[str, Any]:
        run = engine.cancel_run(run_id, reason=req.reason, actor=actor)
        return {
            "runId": run.run_id,
            "state": run.state.value,
            "substate": run.substate,
            "remotePending": run.remote_pending,
        }

    # -- Bundles & Acceptance Decisions --

    @app.get("/v1/bundles", dependencies=[Depends(require_auth)])
    def list_bundles(run_id: str | None = Query(default=None)) -> list[dict[str, Any]]:
        return [b.model_dump(mode="json") for b in engine.repo.list_bundles(run_id)]

    @app.get("/v1/bundles/{bundle_id}", dependencies=[Depends(require_auth)])
    def get_bundle(bundle_id: str) -> dict[str, Any]:
        bundle = engine.repo.get_bundle(bundle_id)
        if bundle is None:
            raise NotFoundError(f"Bundle {bundle_id!r} not found")
        run = engine.repo.get_run(bundle.run_id)
        assert run is not None
        project = engine.repo.get_project(run.project_id)
        assert project is not None
        caps = engine.vcs.capabilities(project, run.target_branch)
        tier = engine.effective_merge_tier(project, run, caps)
        intent = next(
            (i for i in engine.repo.list_merge_intents(run.run_id) if i.bundle_id == bundle_id),
            None,
        )
        candidate = engine.repo.get_candidate(bundle.candidate_id)
        try:
            snapshot = engine.vcs.read_snapshot(project, run.target_branch, candidate.pr_ref)
        except (OSError, InfraError):
            snapshot = None
        return {
            "merge_intent": intent.model_dump(mode="json") if intent else None,
            "remote_snapshot": snapshot.model_dump(mode="json") if snapshot else None,
            "bundle": bundle.model_dump(mode="json"),
            "merge_tier": tier.value,
            "decisions": [d.model_dump(mode="json") for d in engine.repo.list_decisions(bundle_id)],
        }

    @app.post("/v1/bundles/{bundle_id}/decisions", dependencies=[Depends(require_auth)])
    def decide_bundle(
        bundle_id: str,
        req: BundleDecisionRequest,
        actor: Actor = Depends(parse_actor),
    ) -> JSONResponse:
        bundle = engine.repo.get_bundle(bundle_id)
        if bundle is None:
            raise NotFoundError(f"Bundle {bundle_id!r} not found")
        run = engine.repo.get_run(bundle.run_id)
        assert run is not None

        def _do() -> dict[str, Any]:
            decision, updated_run, intent = engine.decide_bundle(
                bundle_id=bundle_id,
                expected_digest=req.digest,
                action=req.action,
                actor=actor,
                clauses=req.clauses,
                actual=req.actual,
                expected=req.expected,
                reason=req.reason,
            )
            remaining = max(
                0,
                updated_run.budget_limits.max_repair_rounds
                - updated_run.budget_usage.repair_rounds_used,
            )
            return {
                "decisionId": decision.decision_id,
                "run": updated_run.model_dump(mode="json"),
                "runId": updated_run.run_id,
                "state": updated_run.state.value,
                "remainingRepairs": remaining,
                "mergeIntent": intent.model_dump(mode="json") if intent else None,
            }

        return JSONResponse(status_code=200, content=_do())

    # -- Exceptions --

    @app.get("/v1/exceptions", dependencies=[Depends(require_auth)])
    def list_exceptions(
        project_id: str | None = Query(default=None),
        run_id: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        return [e.model_dump(mode="json") for e in engine.repo.list_exceptions(project_id, run_id)]

    @app.get("/v1/exceptions/{exception_id}", dependencies=[Depends(require_auth)])
    def get_exception(exception_id: str) -> dict[str, Any]:
        exc = engine.repo.get_exception(exception_id)
        if exc is None:
            raise NotFoundError(f"Exception {exception_id!r} not found")
        return exc.model_dump(mode="json")

    @app.post("/v1/exceptions/{exception_id}/resolve", dependencies=[Depends(require_auth)])
    def resolve_exception(
        exception_id: str,
        req: ResolveExceptionRequest,
        actor: Actor = Depends(parse_actor),
    ) -> dict[str, Any]:
        exc, run = engine.resolve_exception(
            exception_id=exception_id,
            actor=actor,
            note=req.note,
            action=req.action,
            budget_increment=req.budget_increment,
        )
        return {
            "exception": exc.model_dump(mode="json"),
            "run_state": run.state.value,
        }

    # -- SSE Event Stream (/v1/events with Last-Event-ID resume) --

    @app.get("/v1/events", dependencies=[Depends(require_auth)])
    def stream_events(
        request: Request,
        project: str | None = Query(default=None),
        run_id: str | None = Query(default=None, alias="runId"),
        follow: bool = False,
        last_event_id_query: int | None = Query(default=None, alias="lastEventId"),
        last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        after_seq = 0
        if last_event_id_header and last_event_id_header.strip().isdigit():
            after_seq = int(last_event_id_header.strip())
        elif last_event_id_query is not None:
            after_seq = max(0, last_event_id_query)

        def event_generator():
            with engine.repo.transaction():
                latest_seq = engine.repo.latest_event_seq()
                runs = [
                    {"id": r.run_id, "state": r.state, "version": r.version}
                    for r in engine.repo.list_runs(project)
                    if not run_id or r.run_id == run_id
                ]
            snapshot_payload = {
                "snapshot": True,
                "runs": runs,
                "after_seq": after_seq,
                "latest_seq": latest_seq,
                "project": project,
                "runId": run_id,
            }
            yield f"id: {after_seq}\nevent: snapshot\ndata: {json.dumps(snapshot_payload)}\n\n"
            cursor = after_seq
            while True:
                events = engine.repo.list_events(
                    after_seq=cursor, project_id=project, aggregate_id=run_id, limit=1000
                )
                for ev in events:
                    cursor = ev.seq
                    encoded = ev.model_dump_json(by_alias=True)
                    yield f"id: {cursor}\nevent: {ev.type}\ndata: {encoded}\n\n"
                if len(events) == 1000:
                    continue
                if not follow:
                    return
                time.sleep(1)
                try:
                    parse_actor(request)
                except ForbiddenError:
                    return
                yield ": heartbeat\n\n"

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # -- Harness / Experiments --

    @app.get("/v1/harness/metrics", dependencies=[Depends(require_auth)])
    def harness_metrics(project_id: str | None = Query(default=None)) -> dict[str, Any]:
        return engine.compute_harness_metrics(project_id=project_id)

    @app.post("/v1/experiments", dependencies=[Depends(require_auth)])
    def create_experiment(
        req: ProposeExperimentRequest,
        actor: Actor = Depends(parse_actor),
    ) -> JSONResponse:
        exp = engine.propose_experiment(
            project_id=req.project_id,
            hypothesis=req.hypothesis,
            baseline_policy=req.baseline_policy,
            candidate_policy=req.candidate_policy,
            stop_condition=req.stop_condition,
            rollback_policy=req.rollback_policy,
            actor=actor,
        )
        return JSONResponse(status_code=201, content=exp.model_dump(mode="json"))

    @app.get("/v1/experiments/{experiment_id}/report", dependencies=[Depends(require_auth)])
    def get_experiment_report(experiment_id: str) -> dict[str, Any]:
        exp = engine.repo.get_experiment(experiment_id)
        if exp is None:
            raise NotFoundError(f"Experiment {experiment_id!r} not found")
        return {
            "experiment": exp.model_dump(mode="json"),
            "metrics": engine.compute_harness_metrics(project_id=exp.project_id),
        }

    @app.post("/v1/experiments/{experiment_id}/{action}")
    def change_experiment(
        experiment_id: str, action: str, req: dict, actor: Actor = Depends(parse_actor)
    ):
        from forgecruise.harness import change

        return change(engine, experiment_id, action, actor, req.get("seed", 42)).model_dump(
            mode="json"
        )

    @app.post("/v1/runs/{run_id}/regression")
    def regression(run_id: str, req: dict, actor: Actor = Depends(admin)):
        run = engine.repo.get_run(run_id)
        if not run or run.state.value != "Merged" or not req.get("reason", "").strip():
            raise ValidationError("Merged run and reason required")
        return engine._emit(
            event_type="RegressionConfirmed",
            aggregate_id=run_id,
            project_id=run.project_id,
            actor=actor.actor_id,
            data={"reason": req["reason"]},
        ).model_dump(mode="json")

    module = Path(__file__).resolve()
    dist = module.parents[1] / "_web"
    if not dist.is_dir() and module.parents[2].name == "src":
        dist = module.parents[3] / "web" / "dist"
    if dist.is_dir():
        app.mount("/", StaticFiles(directory=dist, html=True))
    return app
