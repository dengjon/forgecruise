"""One project per instance. High entropy credentials never enter the database."""

import hashlib
import re
import secrets

from fastapi import Request

from forgecruise.errors import ForbiddenError, ValidationError
from forgecruise.models import Actor, ActorRole


def verifier(token):
    return hashlib.sha256(token.encode()).hexdigest()


def enroll(
    engine,
    actor_id,
    git_identity,
    role,
    token=None,
    *,
    rotate=False,
    by="bootstrap",
    prehashed=None,
):
    if (
        role not in ("admin", "engineer")
        or not re.fullmatch("[a-zA-Z0-9_.-]{1,100}", actor_id)
        or not git_identity.strip()
    ):
        raise ValidationError("Invalid membership")
    secret = token or secrets.token_urlsafe(40)
    git_identity = git_identity.strip().casefold()
    with engine.repo.transaction():
        existing = engine.repo.execute(
            "SELECT * FROM members WHERE actor_id=? OR git_identity=?", (actor_id, git_identity)
        )
        if engine.repo.execute(
            "SELECT 1 FROM members WHERE verifier=?", (prehashed or verifier(secret),)
        ):
            raise ValidationError("Credential already enrolled")
        if rotate:
            if (
                len(existing) != 1
                or existing[0]["actor_id"] != actor_id
                or existing[0]["git_identity"] != git_identity
                or existing[0]["role"] != role
            ):
                raise ValidationError("Rotation must preserve membership")
            engine.repo.execute("DELETE FROM members WHERE actor_id=?", (actor_id,))
        elif existing:
            raise ValidationError("Already enrolled")
        engine.repo.execute(
            "INSERT INTO members VALUES(?,?,?,?,?)",
            (
                actor_id,
                git_identity,
                role,
                prehashed or verifier(secret),
                engine.clock.now().isoformat(),
            ),
        )
        engine._emit(
            event_type="MemberRotated" if rotate else "MemberIssued",
            project_id=engine.repo.list_projects()[0].project_id,
            actor=by,
            aggregate_id=actor_id,
            data={"role": role},
        )
    return secret


def parse_actor(request: Request) -> Actor:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        rows = request.app.state.engine.repo.execute(
            "SELECT * FROM members WHERE verifier=?", (verifier(auth[7:].strip()),)
        )
        if rows:
            row = rows[0]
            actor = Actor(
                actor_id=row["actor_id"],
                role=ActorRole(row["role"]),
                git_identity=row["git_identity"],
            )
            if (
                request.headers.get("X-ForgeCruise-Actor", actor.actor_id) != actor.actor_id
                or request.headers.get("X-ForgeCruise-Role", actor.role) != actor.role
            ):
                raise ForbiddenError("Credentials do not match the declared actor")
            return actor
    raise ForbiddenError(
        "A personal bearer credential is required", http_status=401, error_code="unauthorized"
    )


def admin(request: Request):
    actor = parse_actor(request)
    if actor.role != ActorRole.ADMIN:
        raise ForbiddenError("Administrator required")
    return actor
