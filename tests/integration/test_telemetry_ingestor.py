"""Real-socket Uvicorn integration tests for the standalone authenticated telemetry ingestor."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
import yaml
from fastapi import FastAPI
from forgecruise.models import RunPhase, RunStage
from forgecruise.telemetry import (
    ExportedRun,
    SQLiteTelemetryHubStore,
    TelemetryBatchRequest,
    TelemetryHeartbeatRequest,
    TelemetryHubConfig,
    TelemetryIngestorConfigError,
    create_ingestor_app,
    hash_telemetry_token,
    open_telemetry_hub_store,
)


@contextmanager
def _run_uvicorn_server(app: FastAPI) -> Iterator[tuple[str, int]]:
    """Run a real Uvicorn HTTP/1.1 server bound to ephemeral loopback port `0`."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    host, port = sock.getsockname()

    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        if not thread.is_alive():
            raise RuntimeError("Uvicorn server thread exited before startup completed")
        time.sleep(0.02)
    assert server.started, "Timed out waiting for Uvicorn server startup"

    try:
        yield host, port
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)
        sock.close()


def _write_tokens_file(path: Path, tokens: list[dict[str, Any]]) -> Path:
    path.write_text(yaml.safe_dump({"tokens": tokens}, sort_keys=False), encoding="utf-8")
    return path


def _sample_batch_dict(
    *,
    workspace_id: str = "ws-primary",
    project_id: str = "proj-alpha",
    source_incarnation: str = "inc-laptop-a",
    source_host: str = "laptop-a",
    source_status_rev: int = 1,
    source_run_id: str = "run-001",
    source_rev: int = 1,
    status_reason: str = "",
) -> dict[str, Any]:
    return {
        "schema_version": "1",
        "workspace_id": workspace_id,
        "project_id": project_id,
        "source_incarnation": source_incarnation,
        "source_host": source_host,
        "source_status_rev": source_status_rev,
        "coverage_gap": False,
        "runs": [
            {
                "source_run_id": source_run_id,
                "spec_id": "FEAT-048",
                "phase": "coding",
                "stage": "full",
                "branch_name": "fc/feat-048",
                "target_branch": "main",
                "status_reason": status_reason,
                "started_at": "2026-12-20T10:00:00Z",
                "updated_at": "2026-12-20T10:01:00Z",
                "source_rev": source_rev,
            }
        ],
        "steps": [],
        "findings": [],
    }


def _sample_heartbeat_dict(
    *,
    workspace_id: str = "ws-primary",
    project_id: str = "proj-alpha",
    source_incarnation: str = "inc-laptop-a",
    source_host: str = "laptop-a",
    heartbeat_seq: int = 1,
    active_run_ids: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "workspace_id": workspace_id,
        "project_id": project_id,
        "source_incarnation": source_incarnation,
        "source_host": source_host,
        "heartbeat_seq": heartbeat_seq,
        "active_run_ids": active_run_ids if active_run_ids is not None else ["run-001"],
    }


def _pad_json_to_exact_bytes(payload: dict[str, Any], target_bytes: int) -> bytes:
    """Serialize `payload` with trailing JSON whitespace so `len(body) == target_bytes`."""
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    assert len(raw) <= target_bytes, f"Base payload {len(raw)} exceeds target {target_bytes}"
    return raw + (b" " * (target_bytes - len(raw)))


def _send_chunked_without_eof(
    host: str,
    port: int,
    *,
    path: str,
    token: str,
    chunks: list[bytes],
    send_eof: bool,
) -> tuple[int, str]:
    """Send raw HTTP/1.1 Transfer-Encoding: chunked request; optionally withhold final 0-chunk."""
    with socket.create_connection((host, port), timeout=5.0) as conn:
        conn.settimeout(5.0)
        headers = (
            f"POST {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Authorization: Bearer {token}\r\n"
            f"Content-Type: application/json\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("ascii")
        conn.sendall(headers)
        for chunk in chunks:
            frame = f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n"
            conn.sendall(frame)
        if send_eof:
            conn.sendall(b"0\r\n\r\n")

        response_bytes = bytearray()
        while True:
            try:
                part = conn.recv(4096)
            except TimeoutError as exc:
                raise AssertionError(
                    "Server stalled waiting for chunked EOF instead of failing fast with 413"
                ) from exc
            if not part:
                break
            response_bytes.extend(part)

    raw_response = response_bytes.decode("utf-8", errors="replace")
    status_line = raw_response.split("\r\n", 1)[0]
    parts = status_line.split(" ", 2)
    assert len(parts) >= 2 and parts[1].isdigit(), f"Malformed HTTP response: {raw_response!r}"
    return int(parts[1]), raw_response


def test_ingestor_fails_closed_on_missing_or_corrupt_configuration(tmp_path: Path) -> None:
    with open_telemetry_hub_store(tmp_path) as store:
        # Blank workspace_id fails closed.
        with pytest.raises(TelemetryIngestorConfigError):
            create_ingestor_app(
                workspace_id="   ",
                registered_projects={"proj-alpha"},
                hub_config=TelemetryHubConfig(token_env="FC_TOKEN"),
                hub_store=store,
                env={"FC_TOKEN": "shared-secret"},
            )

        # Zero configured auth fails closed.
        with pytest.raises(TelemetryIngestorConfigError):
            create_ingestor_app(
                workspace_id="ws-primary",
                registered_projects={"proj-alpha"},
                hub_config=TelemetryHubConfig(),
                hub_store=store,
                env={},
            )

        # Missing or empty env var fails closed.
        with pytest.raises(TelemetryIngestorConfigError):
            create_ingestor_app(
                workspace_id="ws-primary",
                registered_projects={"proj-alpha"},
                hub_config=TelemetryHubConfig(token_env="FC_TOKEN"),
                hub_store=store,
                env={"FC_TOKEN": "   "},
            )

        # tokens_file configured -> STRICTLY disables fallback to shared token_env.
        missing_tokens = tmp_path / "missing-tokens.yaml"
        with pytest.raises(TelemetryIngestorConfigError):
            create_ingestor_app(
                workspace_id="ws-primary",
                registered_projects={"proj-alpha"},
                hub_config=TelemetryHubConfig(
                    token_env="FC_TOKEN",
                    tokens_file=str(missing_tokens),
                ),
                hub_store=store,
                env={"FC_TOKEN": "valid-shared-secret"},
            )

        empty_tokens = tmp_path / "empty-tokens.yaml"
        empty_tokens.write_text("   \n", encoding="utf-8")
        with pytest.raises(TelemetryIngestorConfigError):
            create_ingestor_app(
                workspace_id="ws-primary",
                registered_projects={"proj-alpha"},
                hub_config=TelemetryHubConfig(
                    token_env="FC_TOKEN",
                    tokens_file=str(empty_tokens),
                ),
                hub_store=store,
                env={"FC_TOKEN": "valid-shared-secret"},
            )

        corrupt_yaml = tmp_path / "corrupt-tokens.yaml"
        corrupt_yaml.write_text("tokens: [unterminated\n", encoding="utf-8")
        with pytest.raises(TelemetryIngestorConfigError):
            create_ingestor_app(
                workspace_id="ws-primary",
                registered_projects={"proj-alpha"},
                hub_config=TelemetryHubConfig(
                    token_env="FC_TOKEN",
                    tokens_file=str(corrupt_yaml),
                ),
                hub_store=store,
                env={"FC_TOKEN": "valid-shared-secret"},
            )

        empty_list = tmp_path / "empty-list-tokens.yaml"
        _write_tokens_file(empty_list, [])
        with pytest.raises(TelemetryIngestorConfigError):
            create_ingestor_app(
                workspace_id="ws-primary",
                registered_projects={"proj-alpha"},
                hub_config=TelemetryHubConfig(
                    token_env="FC_TOKEN",
                    tokens_file=str(empty_list),
                ),
                hub_store=store,
                env={"FC_TOKEN": "valid-shared-secret"},
            )

        bad_hash = tmp_path / "bad-hash-tokens.yaml"
        _write_tokens_file(
            bad_hash,
            [
                {
                    "id": "tok-1",
                    "token_sha256": "not-a-sha256",
                    "allowed_incarnations": ["inc-laptop-a"],
                    "allowed_projects": ["proj-alpha"],
                }
            ],
        )
        with pytest.raises(TelemetryIngestorConfigError):
            create_ingestor_app(
                workspace_id="ws-primary",
                registered_projects={"proj-alpha"},
                hub_config=TelemetryHubConfig(tokens_file=str(bad_hash)),
                hub_store=store,
                env={},
            )

        dup_hash = tmp_path / "dup-hash-tokens.yaml"
        digest = hash_telemetry_token("dup-token")
        _write_tokens_file(
            dup_hash,
            [
                {
                    "id": "tok-1",
                    "token_sha256": digest,
                    "allowed_incarnations": ["inc-laptop-a"],
                    "allowed_projects": ["proj-alpha"],
                },
                {
                    "id": "tok-2",
                    "token_sha256": digest,
                    "allowed_incarnations": ["inc-laptop-b"],
                    "allowed_projects": ["proj-alpha"],
                },
            ],
        )
        with pytest.raises(TelemetryIngestorConfigError):
            create_ingestor_app(
                workspace_id="ws-primary",
                registered_projects={"proj-alpha"},
                hub_config=TelemetryHubConfig(tokens_file=str(dup_hash)),
                hub_store=store,
                env={},
            )

    # Read-only hub_store fails closed.
    ro_store = SQLiteTelemetryHubStore(
        tmp_path / ".forgecruise" / "state" / "telemetry_hub.db",
        read_only=True,
    )
    try:
        with pytest.raises(TelemetryIngestorConfigError):
            create_ingestor_app(
                workspace_id="ws-primary",
                registered_projects={"proj-alpha"},
                hub_config=TelemetryHubConfig(token_env="FC_TOKEN"),
                hub_store=ro_store,
                env={"FC_TOKEN": "valid-shared-secret"},
            )
    finally:
        ro_store.close()


def test_real_socket_streamed_size_limits_fixed_and_chunked_before_eof(tmp_path: Path) -> None:
    fixed_now = datetime(2026, 12, 20, 10, 1, 30, tzinfo=UTC)
    max_bytes = 32768
    shared_token = "tok-stream-limit-test"

    with open_telemetry_hub_store(tmp_path) as store:
        app = create_ingestor_app(
            workspace_id="ws-primary",
            registered_projects={"proj-alpha"},
            hub_config=TelemetryHubConfig(
                token_env="FC_TELEMETRY_TOKEN",
                max_batch_bytes=max_bytes,
            ),
            hub_store=store,
            clock=lambda: fixed_now,
            env={"FC_TELEMETRY_TOKEN": shared_token},
        )
        openapi_paths = set(app.openapi().get("paths", {}).keys())
        assert openapi_paths == {"/ingest/health", "/ingest/batch", "/ingest/heartbeat"}

        with _run_uvicorn_server(app) as (host, port):
            base_url = f"http://{host}:{port}"
            headers = {
                "Authorization": f"Bearer {shared_token}",
                "Content-Type": "application/json",
            }
            with httpx.Client(base_url=base_url, timeout=5.0) as client:
                # Exact limit (32768 bytes) succeeds on BOTH endpoints.
                exact_batch = _pad_json_to_exact_bytes(_sample_batch_dict(), max_bytes)
                assert len(exact_batch) == max_bytes
                r_batch_ok = client.post("/ingest/batch", content=exact_batch, headers=headers)
                assert r_batch_ok.status_code == 200
                assert r_batch_ok.json()["accepted_runs"] == 1

                exact_hb = _pad_json_to_exact_bytes(
                    _sample_heartbeat_dict(heartbeat_seq=1), max_bytes
                )
                assert len(exact_hb) == max_bytes
                r_hb_ok = client.post("/ingest/heartbeat", content=exact_hb, headers=headers)
                assert r_hb_ok.status_code == 200
                assert r_hb_ok.json()["applied"] is True

                # +1 byte fixed-length rejected with HTTP 413 on BOTH endpoints.
                over_batch = _pad_json_to_exact_bytes(
                    _sample_batch_dict(source_run_id="run-over-fixed"), max_bytes + 1
                )
                assert len(over_batch) == max_bytes + 1
                r_batch_413 = client.post("/ingest/batch", content=over_batch, headers=headers)
                assert r_batch_413.status_code == 413

                over_hb = _pad_json_to_exact_bytes(
                    _sample_heartbeat_dict(heartbeat_seq=2), max_bytes + 1
                )
                assert len(over_hb) == max_bytes + 1
                r_hb_413 = client.post("/ingest/heartbeat", content=over_hb, headers=headers)
                assert r_hb_413.status_code == 413

            # Chunked Transfer-Encoding (no Content-Length) within exact limit -> 200.
            chunked_ok_batch = _pad_json_to_exact_bytes(
                _sample_batch_dict(source_run_id="run-chunked-ok"), max_bytes
            )
            status_ok_batch, _ = _send_chunked_without_eof(
                host,
                port,
                path="/ingest/batch",
                token=shared_token,
                chunks=[chunked_ok_batch[:16384], chunked_ok_batch[16384:]],
                send_eof=True,
            )
            assert status_ok_batch == 200

            chunked_ok_hb = _pad_json_to_exact_bytes(
                _sample_heartbeat_dict(heartbeat_seq=3), max_bytes
            )
            status_ok_hb, _ = _send_chunked_without_eof(
                host,
                port,
                path="/ingest/heartbeat",
                token=shared_token,
                chunks=[chunked_ok_hb[:16384], chunked_ok_hb[16384:]],
                send_eof=True,
            )
            assert status_ok_hb == 200

            # Chunked Transfer-Encoding exceeding limit with WITHHELD final 0-chunk ->
            # MUST return 413 immediately BEFORE EOF and BEFORE JSON parsing on BOTH endpoints!
            oversized_chunks = [b'{"malformed_unclosed": "' + (b"x" * 20000), b"y" * 20000]
            status_chunked_batch_413, _ = _send_chunked_without_eof(
                host,
                port,
                path="/ingest/batch",
                token=shared_token,
                chunks=oversized_chunks,
                send_eof=False,
            )
            assert status_chunked_batch_413 == 413

            status_chunked_hb_413, _ = _send_chunked_without_eof(
                host,
                port,
                path="/ingest/heartbeat",
                token=shared_token,
                chunks=oversized_chunks,
                send_eof=False,
            )
            assert status_chunked_hb_413 == 413

            # Verify rejected requests did not mutate store state.
            assert (
                store.get_run(
                    workspace_id="ws-primary",
                    project_id="proj-alpha",
                    source_incarnation="inc-laptop-a",
                    source_run_id="run-over-fixed",
                )
                is None
            )
            statuses = store.list_source_statuses(workspace_id="ws-primary")
            assert len(statuses) == 1
            assert statuses[0].last_heartbeat_seq == 3


def test_real_socket_auth_scopes_conflicts_sanitized_422_and_zero_mutation(
    tmp_path: Path,
) -> None:
    fixed_now = datetime(2026, 12, 20, 10, 1, 30, tzinfo=UTC)
    scoped_token = "tok-scoped-laptop-a"
    unregistered_proj_token = "tok-unregistered-proj"
    shared_env_token = "tok-shared-must-be-disabled"

    tokens_file = _write_tokens_file(
        tmp_path / "tokens.yaml",
        [
            {
                "id": "laptop-a",
                "token_sha256": hash_telemetry_token(scoped_token),
                "allowed_incarnations": ["inc-laptop-a"],
                "allowed_projects": ["proj-alpha"],
            },
            {
                "id": "ghost-proj",
                "token_sha256": hash_telemetry_token(unregistered_proj_token),
                "allowed_incarnations": ["inc-laptop-a"],
                "allowed_projects": ["proj-unregistered"],
            },
        ],
    )

    with open_telemetry_hub_store(tmp_path) as store:
        app = create_ingestor_app(
            workspace_id="ws-primary",
            registered_projects=lambda: {"proj-alpha", "proj-beta"},
            hub_config=TelemetryHubConfig(
                token_env="FC_SHARED_TOKEN",
                tokens_file=str(tokens_file),
            ),
            hub_store=store,
            clock=lambda: fixed_now,
            env={"FC_SHARED_TOKEN": shared_env_token},
        )

        with _run_uvicorn_server(app) as (host, port):
            base_url = f"http://{host}:{port}"
            with httpx.Client(base_url=base_url, timeout=5.0) as client:
                # Initial health check.
                health0 = client.get("/ingest/health")
                assert health0.status_code == 200
                assert health0.json()["status"] == "ok"
                assert health0.json()["workspace_id"] == "ws-primary"
                assert health0.json()["sources_seen"] == 0

                # Seed one valid batch + heartbeat with authorized scoped token.
                auth_headers = {"Authorization": f"Bearer {scoped_token}"}
                ok_batch = client.post(
                    "/ingest/batch",
                    json=_sample_batch_dict(source_run_id="run-001", source_rev=1),
                    headers=auth_headers,
                )
                assert ok_batch.status_code == 200

                ok_hb = client.post(
                    "/ingest/heartbeat",
                    json=_sample_heartbeat_dict(heartbeat_seq=1),
                    headers=auth_headers,
                )
                assert ok_hb.status_code == 200

                health1 = client.get("/ingest/health")
                assert health1.status_code == 200
                assert health1.json()["sources_seen"] == 1

                # Snapshot store state before running all rejection cases.
                runs_before = store.list_runs()
                statuses_before = store.list_source_statuses()
                changes_before = store.list_changes_since(0)

                # 1. Missing / wrong / disabled shared token_env -> 401 on BOTH routes.
                for path, body in (
                    ("/ingest/batch", _sample_batch_dict(source_run_id="run-unauth")),
                    ("/ingest/heartbeat", _sample_heartbeat_dict(heartbeat_seq=99)),
                ):
                    assert client.post(path, json=body).status_code == 401
                    assert (
                        client.post(
                            path,
                            json=body,
                            headers={"Authorization": "Basic dXNlcjpwYXNz"},
                        ).status_code
                        == 401
                    )
                    assert (
                        client.post(
                            path,
                            json=body,
                            headers={"Authorization": f"Bearer {shared_env_token}"},
                        ).status_code
                        == 401
                    )

                # 2. Same-hostname spoofing (same source_host="laptop-a", wrong incarnation) -> 403
                #    AND project scope mismatch -> 403 on BOTH routes!
                for path, body in (
                    (
                        "/ingest/batch",
                        _sample_batch_dict(
                            source_incarnation="inc-spoofed",
                            source_host="laptop-a",
                            source_run_id="run-spoof",
                        ),
                    ),
                    (
                        "/ingest/heartbeat",
                        _sample_heartbeat_dict(
                            source_incarnation="inc-spoofed",
                            source_host="laptop-a",
                            heartbeat_seq=50,
                        ),
                    ),
                    (
                        "/ingest/batch",
                        _sample_batch_dict(project_id="proj-beta", source_run_id="run-wrong-proj"),
                    ),
                    (
                        "/ingest/heartbeat",
                        _sample_heartbeat_dict(project_id="proj-beta", heartbeat_seq=51),
                    ),
                ):
                    resp_403 = client.post(path, json=body, headers=auth_headers)
                    assert resp_403.status_code == 403

                # 3. Unregistered project (authorized by token, missing from registry) -> 404.
                ghost_headers = {"Authorization": f"Bearer {unregistered_proj_token}"}
                assert (
                    client.post(
                        "/ingest/batch",
                        json=_sample_batch_dict(project_id="proj-unregistered"),
                        headers=ghost_headers,
                    ).status_code
                    == 404
                )
                assert (
                    client.post(
                        "/ingest/heartbeat",
                        json=_sample_heartbeat_dict(project_id="proj-unregistered"),
                        headers=ghost_headers,
                    ).status_code
                    == 404
                )

                # 4. Workspace ID mismatch -> 409 on BOTH routes.
                assert (
                    client.post(
                        "/ingest/batch",
                        json=_sample_batch_dict(workspace_id="ws-other"),
                        headers=auth_headers,
                    ).status_code
                    == 409
                )
                assert (
                    client.post(
                        "/ingest/heartbeat",
                        json=_sample_heartbeat_dict(workspace_id="ws-other"),
                        headers=auth_headers,
                    ).status_code
                    == 409
                )

                # 5. Revision conflict (divergent payload at same source_rev) -> 409.
                assert (
                    client.post(
                        "/ingest/batch",
                        json=_sample_batch_dict(
                            source_run_id="run-001",
                            source_rev=1,
                            status_reason="divergent-mutation",
                        ),
                        headers=auth_headers,
                    ).status_code
                    == 409
                )

                # 6. Strict 422 without echoing sensitive field values!
                secret_marker = "SENSITIVE_SECRET_VALUE_DO_NOT_ECHO"
                bad_extra_batch = _sample_batch_dict(source_run_id="run-bad-extra")
                bad_extra_batch["runs"][0]["suggested_cli"] = secret_marker
                bad_extra_batch["runs"][0]["branch_name"] = f"bad..{secret_marker}"
                resp_422_batch = client.post(
                    "/ingest/batch", json=bad_extra_batch, headers=auth_headers
                )
                assert resp_422_batch.status_code == 422
                assert secret_marker not in resp_422_batch.text

                bad_extra_hb = _sample_heartbeat_dict(heartbeat_seq=20)
                bad_extra_hb["owner"] = secret_marker
                resp_422_hb = client.post(
                    "/ingest/heartbeat", json=bad_extra_hb, headers=auth_headers
                )
                assert resp_422_hb.status_code == 422
                assert secret_marker not in resp_422_hb.text

                resp_422_json = client.post(
                    "/ingest/batch",
                    content=f'{{"broken": "{secret_marker}'.encode(),
                    headers={**auth_headers, "Content-Type": "application/json"},
                )
                assert resp_422_json.status_code == 422
                assert secret_marker not in resp_422_json.text

                # Verify ZERO state mutation after all rejected requests!
                assert store.list_runs() == runs_before
                assert store.list_source_statuses() == statuses_before
                assert store.list_changes_since(0) == changes_before


def test_real_socket_lifespan_retention_prune(tmp_path: Path) -> None:
    fixed_now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    old_ts = "2026-10-01T00:00:00Z"
    recent_ts = "2026-12-20T11:59:00Z"

    with open_telemetry_hub_store(tmp_path) as store:
        # Pre-seed an expired terminal run, an expired abandoned transient run, and a fresh run.
        store.ingest_batch(
            TelemetryBatchRequest(
                workspace_id="ws-primary",
                project_id="proj-alpha",
                source_incarnation="inc-laptop-a",
                source_host="laptop-a",
                source_status_rev=1,
                runs=[
                    ExportedRun(
                        source_run_id="run-expired-term",
                        spec_id="FEAT-001",
                        phase=RunPhase.MERGED,
                        stage=RunStage.FULL,
                        branch_name="fc/feat-001",
                        target_branch="main",
                        started_at=old_ts,
                        updated_at=old_ts,
                        finished_at=old_ts,
                        source_rev=1,
                    ),
                    ExportedRun(
                        source_run_id="run-expired-abandoned",
                        spec_id="FEAT-002",
                        phase=RunPhase.CODING,
                        stage=RunStage.FULL,
                        branch_name="fc/feat-002",
                        target_branch="main",
                        started_at=old_ts,
                        updated_at=old_ts,
                        source_rev=1,
                    ),
                    ExportedRun(
                        source_run_id="run-fresh",
                        spec_id="FEAT-003",
                        phase=RunPhase.CODING,
                        stage=RunStage.FULL,
                        branch_name="fc/feat-003",
                        target_branch="main",
                        started_at=recent_ts,
                        updated_at=recent_ts,
                        source_rev=1,
                    ),
                ],
            ),
            now_utc=fixed_now,
        )
        assert len(store.list_runs()) == 3

        app = create_ingestor_app(
            workspace_id="ws-primary",
            registered_projects={"proj-alpha"},
            hub_config=TelemetryHubConfig(
                token_env="FC_TOKEN",
                retention_days=30,
            ),
            hub_store=store,
            clock=lambda: fixed_now,
            env={"FC_TOKEN": "prune-test-token"},
            prune_interval_sec=0.2,
        )

        with _run_uvicorn_server(app) as (host, port):
            with httpx.Client(base_url=f"http://{host}:{port}", timeout=5.0) as client:
                health = client.get("/ingest/health")
                assert health.status_code == 200
            # Startup lifespan retention prune deleted expired terminal + abandoned runs.
            remaining_ids = [r.source_run_id for r in store.list_runs()]
            assert remaining_ids == ["run-fresh"]

            # Also verify a heartbeat request works cleanly against the running server.
            with httpx.Client(base_url=f"http://{host}:{port}", timeout=5.0) as client:
                auth_headers = {"Authorization": "Bearer prune-test-token"}
                hb_resp = client.post(
                    "/ingest/heartbeat",
                    json=TelemetryHeartbeatRequest(
                        workspace_id="ws-primary",
                        project_id="proj-alpha",
                        source_incarnation="inc-laptop-a",
                        source_host="laptop-a",
                        heartbeat_seq=1,
                        active_run_ids=["run-fresh"],
                    ).model_dump(mode="json"),
                    headers=auth_headers,
                )
                assert hb_resp.status_code == 200
                assert hb_resp.json()["refreshed_runs"] == 1

                # Cross-batch replay of an unseen pre-floor run: Batch 1 drops the run and
                # persists its tombstone; Batch 2 ignores its split children with HTTP 200.
                hist_batch_1 = _sample_batch_dict(
                    source_run_id="run-unseen-pre-floor",
                    source_rev=1,
                )
                hist_batch_1["runs"][0]["phase"] = "merged"
                hist_batch_1["runs"][0]["started_at"] = old_ts
                hist_batch_1["runs"][0]["updated_at"] = old_ts
                hist_batch_1["runs"][0]["finished_at"] = old_ts
                r_hist_1 = client.post("/ingest/batch", json=hist_batch_1, headers=auth_headers)
                assert r_hist_1.status_code == 200
                assert r_hist_1.json()["ignored_runs"] == 1

                hist_batch_2 = {
                    "schema_version": "1",
                    "workspace_id": "ws-primary",
                    "project_id": "proj-alpha",
                    "source_incarnation": "inc-laptop-a",
                    "source_host": "laptop-a",
                    "source_status_rev": 1,
                    "coverage_gap": False,
                    "runs": [
                        {
                            "source_run_id": "run-fresh-after-prune",
                            "spec_id": "FEAT-004",
                            "phase": "coding",
                            "stage": "full",
                            "branch_name": "fc/feat-004",
                            "target_branch": "main",
                            "started_at": recent_ts,
                            "updated_at": recent_ts,
                            "source_rev": 1,
                        }
                    ],
                    "steps": [
                        {
                            "source_run_id": "run-unseen-pre-floor",
                            "step_id": "step-hist-split-1",
                            "seq": 1,
                            "round_num": 0,
                            "kind": "coding",
                            "status": "passed",
                            "started_at": old_ts,
                            "source_rev": 1,
                        }
                    ],
                    "findings": [
                        {
                            "source_run_id": "run-unseen-pre-floor",
                            "finding_id": "finding-hist-split-1",
                            "round_num": 0,
                            "severity": "minor",
                            "category": "style",
                            "title": "Old finding",
                            "source_rev": 1,
                        }
                    ],
                }
                r_hist_2 = client.post("/ingest/batch", json=hist_batch_2, headers=auth_headers)
                assert r_hist_2.status_code == 200
                body_2 = r_hist_2.json()
                assert body_2["accepted_runs"] == 1
                assert body_2["ignored_steps"] == 1
                assert body_2["ignored_findings"] == 1
                assert {r.source_run_id for r in store.list_runs()} == {
                    "run-fresh",
                    "run-fresh-after-prune",
                }
