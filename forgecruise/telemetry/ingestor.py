"""Standalone fail-closed authenticated FastAPI collector for ForgeCruise telemetry."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from forgecruise import __version__
from forgecruise.telemetry.hub import (
    SQLiteTelemetryHubStore,
    TelemetryOrphanReferenceError,
    TelemetryRevisionConflictError,
)
from forgecruise.telemetry.models import (
    TelemetryBatchRequest,
    TelemetryBatchResult,
    TelemetryHealthResponse,
    TelemetryHeartbeatRequest,
    TelemetryHeartbeatResult,
    TelemetryHubConfig,
)

logger = logging.getLogger(__name__)

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class TelemetryIngestorConfigError(ValueError):
    """Raised when the telemetry ingestor fails closed due to missing or invalid configuration."""


def hash_telemetry_token(raw_token: str) -> str:
    """Return the lowercase SHA-256 hex digest for a raw telemetry Bearer token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_scope_list(values: list[str], *, field_name: str) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for item in values:
        cleaned = item.strip()
        if not cleaned:
            raise ValueError(f"{field_name} entries cannot be empty")
        if cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    if not normalized:
        raise ValueError(f"{field_name} must contain at least one entry")
    return normalized


class TelemetryTokenEntry(BaseModel):
    """Single server-bound token entry loaded from `hub_config.tokens_file`."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    token_sha256: str
    allowed_incarnations: list[str] = Field(min_length=1)
    allowed_projects: list[str] = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def _strip_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("token_sha256")
    @classmethod
    def _validate_token_sha256(cls, value: str) -> str:
        cleaned = value.strip()
        if not _SHA256_HEX_RE.match(cleaned):
            raise ValueError("token_sha256 must be a 64-character hexadecimal SHA-256 digest")
        return cleaned.lower()

    @field_validator("allowed_incarnations")
    @classmethod
    def _validate_allowed_incarnations(cls, values: list[str]) -> list[str]:
        return _normalize_scope_list(values, field_name="allowed_incarnations")

    @field_validator("allowed_projects")
    @classmethod
    def _validate_allowed_projects(cls, values: list[str]) -> list[str]:
        return _normalize_scope_list(values, field_name="allowed_projects")


class TelemetryTokensFile(BaseModel):
    """Strict YAML document schema for `hub_config.tokens_file`."""

    model_config = ConfigDict(extra="forbid")

    tokens: list[TelemetryTokenEntry] = Field(min_length=1)


@dataclass(frozen=True)
class _AuthPrincipal:
    token_sha256: str
    allowed_incarnations: frozenset[str] | None
    allowed_projects: frozenset[str] | None


def _load_auth_principals(
    hub_config: TelemetryHubConfig,
    env: Mapping[str, str],
) -> tuple[_AuthPrincipal, ...]:
    """Load Bearer token digests, failing closed on missing/empty/corrupt config."""
    if hub_config.tokens_file is not None:
        # Strictly disable fallback to shared `token_env` whenever `tokens_file` is configured.
        token_path = Path(hub_config.tokens_file).expanduser()
        if not token_path.is_file():
            raise TelemetryIngestorConfigError(
                f"Configured telemetry tokens_file does not exist or is not a file: {token_path}"
            )
        try:
            raw_text = token_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise TelemetryIngestorConfigError(
                f"Unable to read telemetry tokens_file {token_path}: {exc}"
            ) from exc

        if not raw_text.strip():
            raise TelemetryIngestorConfigError(
                f"Configured telemetry tokens_file is empty: {token_path}"
            )

        try:
            parsed = yaml.safe_load(raw_text)
        except yaml.YAMLError as exc:
            raise TelemetryIngestorConfigError(
                f"Malformed YAML in telemetry tokens_file {token_path}: {exc}"
            ) from exc

        if not isinstance(parsed, dict):
            raise TelemetryIngestorConfigError(
                f"Telemetry tokens_file must contain a YAML mapping with a 'tokens' list: "
                f"{token_path}"
            )

        try:
            doc = TelemetryTokensFile.model_validate(parsed)
        except ValidationError as exc:
            raise TelemetryIngestorConfigError(
                f"Invalid telemetry tokens_file schema in {token_path}"
            ) from exc

        seen_hashes: set[str] = set()
        principals: list[_AuthPrincipal] = []
        for entry in doc.tokens:
            if entry.token_sha256 in seen_hashes:
                raise TelemetryIngestorConfigError(
                    f"Duplicate token_sha256 entry in telemetry tokens_file: {token_path}"
                )
            seen_hashes.add(entry.token_sha256)
            principals.append(
                _AuthPrincipal(
                    token_sha256=entry.token_sha256,
                    allowed_incarnations=frozenset(entry.allowed_incarnations),
                    allowed_projects=frozenset(entry.allowed_projects),
                )
            )
        return tuple(principals)

    if not hub_config.token_env:
        raise TelemetryIngestorConfigError(
            "Telemetry ingestor requires either hub_config.tokens_file or hub_config.token_env"
        )

    raw_env_token = env.get(hub_config.token_env, "").strip()
    if not raw_env_token:
        raise TelemetryIngestorConfigError(
            f"Telemetry ingestor token environment variable {hub_config.token_env!r} is missing "
            "or empty"
        )
    return (
        _AuthPrincipal(
            token_sha256=hash_telemetry_token(raw_env_token),
            allowed_incarnations=None,
            allowed_projects=None,
        ),
    )


def _authenticate_bearer(
    request: Request,
    principals: tuple[_AuthPrincipal, ...],
) -> _AuthPrincipal:
    """Authenticate `Authorization: Bearer <token>` in constant time against SHA-256 hashes."""
    auth_header = request.headers.get("authorization")
    if not auth_header:
        raise HTTPException(
            status_code=401,
            detail="Missing Bearer authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=401,
            detail="Invalid Bearer authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )
    raw_token = parts[1].strip()
    if not raw_token or any(ch.isspace() for ch in raw_token):
        raise HTTPException(
            status_code=401,
            detail="Invalid Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    presented_digest = hash_telemetry_token(raw_token)
    matched: _AuthPrincipal | None = None
    for principal in principals:
        if hmac.compare_digest(presented_digest, principal.token_sha256):
            matched = principal
    if matched is None:
        raise HTTPException(
            status_code=401,
            detail="Unauthorized telemetry token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return matched


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    """Stream-read request body enforcing `max_bytes` BEFORE EOF or JSON parsing."""
    raw_content_length = request.headers.get("content-length")
    if raw_content_length is not None:
        try:
            declared_length = int(raw_content_length.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc
        if declared_length < 0:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header")
        if declared_length > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Request body exceeds maximum allowed size of {max_bytes} bytes",
            )

    chunks: list[bytes] = []
    total_bytes = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Request body exceeds maximum allowed size of {max_bytes} bytes",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_strict_json_model[ModelT: BaseModel](raw_body: bytes, model_cls: type[ModelT]) -> ModelT:
    """Parse JSON and validate against `model_cls` without echoing sensitive input values."""
    try:
        decoded_text = raw_body.decode("utf-8")
        payload = json.loads(decoded_text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "loc": ["body"],
                    "msg": "Invalid JSON payload",
                    "type": "json_invalid",
                }
            ],
        ) from exc

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "loc": ["body"],
                    "msg": "Request body must be a JSON object",
                    "type": "dict_type",
                }
            ],
        )

    try:
        return model_cls.model_validate(payload)
    except ValidationError as exc:
        sanitized_errors = [
            {
                "loc": list(err.get("loc", ())),
                "msg": str(err.get("msg", "Validation error")),
                "type": str(err.get("type", "value_error")),
            }
            for err in exc.errors(include_url=False, include_input=False)
        ]
        raise HTTPException(status_code=422, detail=sanitized_errors) from exc


def _resolve_projects(
    registered_projects: set[str] | Callable[[], set[str]],
) -> set[str]:
    resolved = registered_projects() if callable(registered_projects) else registered_projects
    return {item.strip() for item in resolved if item and item.strip()}


def _authorize_request_scope(
    *,
    principal: _AuthPrincipal,
    expected_workspace_id: str,
    payload_workspace_id: str,
    payload_project_id: str,
    payload_source_incarnation: str,
    registered_projects: set[str] | Callable[[], set[str]],
) -> None:
    """Enforce token incarnation/project scope (403), workspace match (409), and registry (404)."""
    if (
        principal.allowed_incarnations is not None
        and payload_source_incarnation not in principal.allowed_incarnations
    ):
        raise HTTPException(
            status_code=403,
            detail="Source incarnation is not authorized for this token",
        )
    if (
        principal.allowed_projects is not None
        and payload_project_id not in principal.allowed_projects
    ):
        raise HTTPException(
            status_code=403,
            detail="Project is not authorized for this token",
        )
    if payload_workspace_id != expected_workspace_id:
        raise HTTPException(
            status_code=409,
            detail="Workspace ID does not match ingestor configuration",
        )
    if payload_project_id not in _resolve_projects(registered_projects):
        raise HTTPException(
            status_code=404,
            detail="Project is not registered in this workspace",
        )


def create_ingestor_app(
    *,
    workspace_id: str,
    registered_projects: set[str] | Callable[[], set[str]],
    hub_config: TelemetryHubConfig,
    hub_store: SQLiteTelemetryHubStore,
    clock: Callable[[], datetime] | None = None,
    env: Mapping[str, str] | None = None,
    prune_interval_sec: float = 3600.0,
) -> FastAPI:
    """Create the standalone authenticated FastAPI telemetry collector application."""
    cleaned_workspace_id = workspace_id.strip()
    if not cleaned_workspace_id:
        raise TelemetryIngestorConfigError("Telemetry ingestor workspace_id cannot be blank")
    if hub_store.read_only:
        raise TelemetryIngestorConfigError("Telemetry ingestor requires a writable hub_store")
    if prune_interval_sec <= 0:
        raise TelemetryIngestorConfigError("prune_interval_sec must be positive")

    resolved_env: Mapping[str, str] = os.environ if env is None else env
    principals = _load_auth_principals(hub_config, resolved_env)

    def _now_utc() -> datetime:
        current = clock() if clock is not None else datetime.now(UTC)
        if current.tzinfo is None:
            return current.replace(tzinfo=UTC)
        return current.astimezone(UTC)

    def _run_retention_prune() -> None:
        now_dt = _now_utc()
        terminal_cutoff = _format_utc_iso(now_dt - timedelta(days=hub_config.retention_days))
        abandoned_delta = max(
            timedelta(days=hub_config.retention_days),
            timedelta(seconds=hub_config.stale_run_timeout_sec),
        )
        abandoned_cutoff = _format_utc_iso(now_dt - abandoned_delta)
        hub_store.prune_before(terminal_cutoff, abandoned_cutoff, now_utc=now_dt)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        stop_event = asyncio.Event()
        await asyncio.to_thread(_run_retention_prune)

        async def _periodic_prune_loop() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=prune_interval_sec)
                    break
                except TimeoutError:
                    pass
                try:
                    await asyncio.to_thread(_run_retention_prune)
                except Exception:
                    logger.exception("Periodic telemetry retention prune failed")

        prune_task = asyncio.create_task(_periodic_prune_loop())
        try:
            yield
        finally:
            stop_event.set()
            prune_task.cancel()
            with suppress(asyncio.CancelledError):
                await prune_task

    app = FastAPI(
        title="ForgeCruise Telemetry Ingestor",
        version=__version__,
        lifespan=lifespan,
    )

    @app.get("/ingest/health", response_model=TelemetryHealthResponse)
    async def ingest_health() -> TelemetryHealthResponse:
        sources_seen = await asyncio.to_thread(
            hub_store.sources_seen_count,
            workspace_id=cleaned_workspace_id,
        )
        return TelemetryHealthResponse(
            status="ok",
            version=__version__,
            workspace_id=cleaned_workspace_id,
            sources_seen=sources_seen,
        )

    @app.post("/ingest/batch", response_model=TelemetryBatchResult)
    async def ingest_batch(request: Request) -> TelemetryBatchResult:
        principal = _authenticate_bearer(request, principals)
        raw_body = await _read_bounded_body(request, hub_config.max_batch_bytes)
        batch_req = _parse_strict_json_model(raw_body, TelemetryBatchRequest)
        _authorize_request_scope(
            principal=principal,
            expected_workspace_id=cleaned_workspace_id,
            payload_workspace_id=batch_req.workspace_id,
            payload_project_id=batch_req.project_id,
            payload_source_incarnation=batch_req.source_incarnation,
            registered_projects=registered_projects,
        )
        try:
            return await asyncio.to_thread(
                hub_store.ingest_batch,
                batch_req,
                now_utc=_now_utc(),
                freshness_window_sec=hub_config.stale_run_timeout_sec,
            )
        except TelemetryRevisionConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail="Telemetry revision conflict detected",
            ) from exc
        except TelemetryOrphanReferenceError as exc:
            raise HTTPException(
                status_code=409,
                detail="Telemetry step or finding references an unknown parent run",
            ) from exc

    @app.post("/ingest/heartbeat", response_model=TelemetryHeartbeatResult)
    async def ingest_heartbeat(request: Request) -> TelemetryHeartbeatResult:
        principal = _authenticate_bearer(request, principals)
        raw_body = await _read_bounded_body(request, hub_config.max_batch_bytes)
        hb_req = _parse_strict_json_model(raw_body, TelemetryHeartbeatRequest)
        _authorize_request_scope(
            principal=principal,
            expected_workspace_id=cleaned_workspace_id,
            payload_workspace_id=hb_req.workspace_id,
            payload_project_id=hb_req.project_id,
            payload_source_incarnation=hb_req.source_incarnation,
            registered_projects=registered_projects,
        )
        return await asyncio.to_thread(
            hub_store.record_heartbeat,
            hb_req,
            now_utc=_now_utc(),
        )

    return app
