"""Domain errors with HTTP status codes and deterministic CLI exit codes.

CLI exit code contract (docs/architecture.md):
  0 - success
  2 - validation / format / semantic error (HTTP 400 / 422)
  3 - optimistic lock or idempotency conflict (HTTP 412 / 409)
  4 - authorization / anti-self-approval / protected-path / gate blocked (HTTP 403)
  5 - remote hosting or infrastructure failure (HTTP 502 / 503)
  6 - multi-dimensional budget fuse exhausted (HTTP 429 / 409)
"""

from __future__ import annotations

from enum import IntEnum
from typing import Any


class ExitCode(IntEnum):
    SUCCESS = 0
    VALIDATION = 2
    CONFLICT = 3
    FORBIDDEN = 4
    INFRA = 5
    BUDGET = 6


class ForgeCruiseError(Exception):
    """Base error with deterministic HTTP status and CLI exit code."""

    http_status: int = 400
    exit_code: ExitCode = ExitCode.VALIDATION
    error_code: str = "forgecruise_error"

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        http_status: int | None = None,
        exit_code: ExitCode | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}
        if http_status is not None:
            self.http_status = http_status
        if exit_code is not None:
            self.exit_code = exit_code
        if error_code is not None:
            self.error_code = error_code

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": self.error_code,
            "message": self.message,
            "details": self.details,
            "exit_code": int(self.exit_code),
        }


class ValidationError(ForgeCruiseError):
    http_status = 422
    exit_code = ExitCode.VALIDATION
    error_code = "validation_error"


class NotFoundError(ForgeCruiseError):
    http_status = 404
    exit_code = ExitCode.VALIDATION
    error_code = "not_found"


class OptimisticLockError(ForgeCruiseError):
    http_status = 412
    exit_code = ExitCode.CONFLICT
    error_code = "optimistic_lock_conflict"


class IdempotencyConflictError(ForgeCruiseError):
    http_status = 409
    exit_code = ExitCode.CONFLICT
    error_code = "idempotency_conflict"


class StateTransitionError(ForgeCruiseError):
    http_status = 409
    exit_code = ExitCode.CONFLICT
    error_code = "invalid_state_transition"


class LeaseStaleError(ForgeCruiseError):
    http_status = 409
    exit_code = ExitCode.CONFLICT
    error_code = "stale_lease_epoch"


class ForbiddenError(ForgeCruiseError):
    http_status = 403
    exit_code = ExitCode.FORBIDDEN
    error_code = "forbidden"


class SelfApprovalError(ForbiddenError):
    error_code = "self_approval_forbidden"


class ProtectedPathViolationError(ForbiddenError):
    error_code = "protected_path_violation"


class EvidenceInvalidError(ForbiddenError):
    error_code = "evidence_invalid"


class GateBlockedError(ForbiddenError):
    error_code = "gate_blocked"


class InfraError(ForgeCruiseError):
    http_status = 502
    exit_code = ExitCode.INFRA
    error_code = "infra_error"


class BudgetExhaustedError(ForgeCruiseError):
    http_status = 429
    exit_code = ExitCode.BUDGET
    error_code = "budget_exhausted"


class PatchConflictError(ForgeCruiseError):
    http_status = 409
    exit_code = ExitCode.CONFLICT
    error_code = "patch_conflict"
