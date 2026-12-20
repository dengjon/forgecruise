"""Local bearer token authentication & actor identity extraction."""

from __future__ import annotations

import hmac

from fastapi import Header

from planferry.errors import ForbiddenError
from planferry.models import Actor, ActorRole


def verify_bearer_token(
    expected_token: str,
    authorization: str | None,
    x_token: str | None,
) -> None:
    """Verify local daemon bearer token using constant-time comparison."""
    provided: str | None = None
    if authorization and authorization.lower().startswith("bearer "):
        provided = authorization[7:].strip()
    elif x_token:
        provided = x_token.strip()
    if not provided or not hmac.compare_digest(provided, expected_token):
        raise ForbiddenError(
            "Invalid or missing local daemon authentication token",
            http_status=401,
            error_code="unauthorized",
        )


def parse_actor(
    x_actor: str | None = Header(default=None, alias="X-PlanFerry-Actor"),
    x_role: str | None = Header(default=None, alias="X-PlanFerry-Role"),
) -> Actor:
    actor_id = (x_actor or "local-engineer").strip()
    role_raw = (x_role or ActorRole.ENGINEER.value).strip().lower()
    try:
        role = ActorRole(role_raw)
    except ValueError:
        role = ActorRole.ENGINEER
    return Actor(actor_id=actor_id, role=role)
