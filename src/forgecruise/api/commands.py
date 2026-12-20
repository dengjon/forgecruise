"""FastAPI route wrapper for conditional, replayable commands."""

import inspect
import json
from contextlib import nullcontext
from functools import wraps
from threading import RLock

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from forgecruise.api.auth import parse_actor
from forgecruise.canonical import sha256_canonical
from forgecruise.errors import (
    ForbiddenError,
    IdempotencyConflictError,
    OptimisticLockError,
    ValidationError,
)
from forgecruise.receipts import receipt


def precondition(repo, params):
    for name, read, field in [
        ("plan_id", repo.get_plan, "etag"),
        ("revision_id", repo.get_revision, "content_digest"),
        ("comment_id", repo.get_comment, "clause_digest"),
        ("bundle_id", repo.get_bundle, "bundle_digest"),
        ("run_id", repo.get_run, "version"),
        ("exception_id", repo.get_exception, "exception_id"),
    ]:
        if name in params:
            obj = read(params[name])
            return str(getattr(obj, field)) if obj else "*"
    return "*"


def commands(engine):
    locks = [RLock() for _ in range(64)]
    repo = engine.repo

    class CommandRoute(APIRoute):
        def __init__(self, path, endpoint, **kwargs):
            if kwargs.get("methods", ["GET"])[0] not in ("PATCH", "POST", "DELETE", "PUT"):
                super().__init__(path, endpoint, **kwargs)
                return
            signature = inspect.signature(endpoint, eval_str=True)

            @wraps(endpoint)
            def invoke(*, command_request: Request, **values):
                request = command_request
                actor = parse_actor(request)
                projects = repo.list_projects()
                if len(projects) != 1:
                    raise ForbiddenError(
                        "Initialize one project per instance with forgecruise init"
                    )
                project = projects[0].project_id
                key = request.headers.get("Idempotency-Key", "").strip()
                version = request.headers.get("If-Match", "").strip()
                if not key or len(key) > 200 or not version:
                    raise ValidationError("Idempotency-Key and If-Match required", http_status=428)
                operation = request.method + " " + request.url.path
                identity = (project, actor.actor_id, operation, key)
                payload = jsonable_encoder(values)
                digest = sha256_canonical([payload, version])
                external = request.url.path.endswith(
                    (
                        "/approve",
                        "/decisions",
                        "/drive",
                        "/retry",
                        "/reconcile",
                        "/cancel",
                        "/eval-l1",
                    )
                )
                with (
                    locks[hash(identity) % len(locks)],
                    nullcontext() if external else repo.transaction(),
                ):
                    record = repo.get_idempotency_record(*identity)
                    if record:
                        if record[0] != digest:
                            raise IdempotencyConflictError("Key reused with different input")
                        return JSONResponse(record[2], status_code=record[1])
                    if not path.endswith("/draft") and version != precondition(
                        repo, request.path_params
                    ):
                        raise OptimisticLockError("Resource changed. Reload before retrying")
                    if request.app.state.paused:
                        raise ForbiddenError("Instance is paused pending reconciliation")
                    with receipt(identity, digest) if external else nullcontext():
                        result = endpoint(**values)
                    response = (
                        result
                        if isinstance(result, JSONResponse)
                        else JSONResponse(jsonable_encoder(result))
                    )
                    if external:
                        with repo.transaction():
                            repo.execute(
                                "UPDATE idempotency_records SET status_code=?,response_json=? "
                                "WHERE project_id=? AND actor=? AND operation=? "
                                "AND idempotency_key=? "
                                "AND request_digest=? AND status_code=202",
                                (response.status_code, response.body.decode(), *identity, digest),
                            )
                    repo.save_idempotency_record(
                        *identity,
                        digest,
                        response.status_code,
                        json.loads(response.body),
                        engine.clock.now(),
                    )
                    return response

            invoke.__signature__ = signature.replace(
                parameters=[
                    *signature.parameters.values(),
                    inspect.Parameter(
                        "command_request", inspect.Parameter.KEYWORD_ONLY, annotation=Request
                    ),
                ]
            )
            super().__init__(path, invoke, **kwargs)

    return CommandRoute
