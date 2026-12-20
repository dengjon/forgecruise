"""Integration tests for FastAPI control plane (/v1 HTTP + SSE + auth + idempotency)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from forgecruise.api.app import create_app
from forgecruise.engine import ForgeCruiseEngine
from forgecruise.sim.clock import VirtualClock
from forgecruise.sim.sim_agent import SimAgent, SimVerifier
from forgecruise.sim.sim_vcs import SimVCSProvider
from forgecruise.storage.object_store import InMemoryObjectStore
from forgecruise.storage.sqlite_repo import SQLiteRepository


def _make_client(tmp_path) -> tuple[TestClient, SQLiteRepository, str]:
    token = "test-secret-token"
    clock = VirtualClock()
    repo = SQLiteRepository(":memory:")
    engine = ForgeCruiseEngine(
        repo=repo,
        object_store=InMemoryObjectStore(),
        vcs=SimVCSProvider(),
        agent=SimAgent(clock=clock),
        verifier=SimVerifier(),
        clock=clock,
    )
    from forgecruise.api.auth import enroll

    engine.create_project(project_id="core", name="Core", repo_path=str(tmp_path))
    for actor in ("eng-a", "eng-b"):
        enroll(engine, actor, actor, "engineer", token=token + actor)
    app = create_app(engine)
    return TestClient(app), repo, token


def _headers(
    token: str,
    *,
    actor: str = "eng-a",
    role: str = "engineer",
    idempotency_key: str | None = None,
    if_match: str | None = None,
    last_event_id: str | None = None,
) -> dict[str, str]:
    import uuid

    h = {
        "Idempotency-Key": uuid.uuid4().hex,
        "If-Match": "*",
        "Authorization": f"Bearer {token}{actor}",
        "X-ForgeCruise-Actor": actor,
        "X-ForgeCruise-Role": role,
    }
    if idempotency_key:
        h["Idempotency-Key"] = idempotency_key
    if if_match:
        h["If-Match"] = if_match
    if last_event_id is not None:
        h["Last-Event-ID"] = last_event_id
    return h


def test_auth_idempotency_412_sync_lifecycle_and_sse_resume(tmp_path: Path) -> None:
    client, repo, token = _make_client(tmp_path)
    try:
        # Healthz open, /v1 requires auth
        health = client.get("/healthz")
        assert health.status_code == 200 and health.json()["stalled_runs"] == 0
        assert client.get("/v1/projects").status_code == 401

        assert client.get("/v1/me", headers=_headers(token, role="admin")).status_code == 403
        assert (
            client.post(
                "/v1/plans",
                json={"project_id": "core", "plan_id": "x", "draft": {"title": "x"}},
                headers={"Authorization": f"Bearer {token}eng-a"},
            ).status_code
            == 428
        )
        # Capabilities endpoint
        caps = client.get("/v1/projects/core/capabilities", headers=_headers(token))
        assert caps.status_code == 200
        assert caps.json()["merge_tier"] == "protected_auto_merge"

        # Create plan
        plan_payload = {
            "project_id": "core",
            "plan_id": "plan-http",
            "draft": {
                "title": "HTTP End-to-End",
                "clauses": [{"clause_id": "C1", "title": "Core clause"}],
            },
        }
        p_res = client.post("/v1/plans", json=plan_payload, headers=_headers(token, actor="eng-a"))
        assert p_res.status_code == 201
        headers = _headers(token, idempotency_key="k1")
        payload = {**plan_payload, "plan_id": "second"}
        first = client.post("/v1/plans", json=payload, headers=headers)
        assert first.status_code == 201
        assert client.post("/v1/plans", json=payload, headers=headers).json() == first.json()
        assert client.post("/v1/plans", json=plan_payload, headers=headers).status_code == 409
        etag_v1 = p_res.json()["etag"]

        # Update draft -> v2; stale update -> 412 with diff
        p_v2 = client.patch(
            "/v1/plans/plan-http/draft",
            json={"draft": {**plan_payload["draft"], "title": "HTTP Updated"}},
            headers=_headers(token, actor="eng-a", if_match=etag_v1),
        )
        assert p_v2.status_code == 200
        p_412 = client.patch(
            "/v1/plans/plan-http/draft",
            json={"draft": {**plan_payload["draft"], "title": "HTTP Stale"}},
            headers=_headers(token, actor="eng-b", if_match=etag_v1),
        )
        assert p_412.status_code == 412
        assert "title" in p_412.json()["details"]["diff"]["fields"]

        # Git-native export & import via /v1/plans/{id}/sync
        yaml_file = tmp_path / ".forgecruise" / "plans" / "plan-http.yaml"
        exp_res = client.post(
            "/v1/plans/plan-http/sync",
            json={"direction": "export", "path": str(yaml_file)},
            headers=_headers(token, if_match=p_v2.json()["etag"]),
        )
        assert exp_res.status_code == 200 and yaml_file.exists()

        # Freeze revision & approve (eng-b approves eng-a's revision)
        rev_res = client.post(
            "/v1/plans/plan-http/revisions",
            json={},
            headers=_headers(token, actor="eng-a", if_match=p_v2.json()["etag"]),
        )
        assert rev_res.status_code == 201
        rev_id = rev_res.json()["revision_id"]
        rev_digest = rev_res.json()["content_digest"]

        # Self-approval -> 403
        bad_app = client.post(
            f"/v1/revisions/{rev_id}/approve",
            json={"expected_digest": rev_digest},
            headers=_headers(token, actor="eng-a", if_match=rev_digest),
        )
        assert bad_app.status_code == 403

        app_res = client.post(
            f"/v1/revisions/{rev_id}/approve",
            json={"expected_digest": rev_digest},
            headers=_headers(token, actor="eng-b", idempotency_key="app-1", if_match=rev_digest),
        )
        assert app_res.status_code == 200
        run_id = app_res.json()["runId"]

        detail = client.get(f"/v1/runs/{run_id}", headers=_headers(token)).json()
        assert detail["progress"]["next_action"] == "plan"
        assert (
            client.get("/v1/runs", headers=_headers(token)).json()[0]["progress"]["next_action"]
            == "plan"
        )
        # Drive run -> Ready -> Accept -> Merged
        drv = client.post(f"/v1/runs/{run_id}/drive", headers=_headers(token, if_match="1"))
        assert drv.status_code == 200 and drv.json()["state"] == "Ready"
        bundle_id = drv.json()["active_bundle_id"]
        bnd = client.get(f"/v1/bundles/{bundle_id}", headers=_headers(token)).json()["bundle"]

        acc = client.post(
            f"/v1/bundles/{bundle_id}/decisions",
            json={"digest": bnd["bundle_digest"], "action": "accept"},
            headers=_headers(
                token, actor="eng-b", idempotency_key="dec-1", if_match=bnd["bundle_digest"]
            ),
        )
        assert acc.status_code == 200
        assert acc.json()["state"] == "Merged"

        # Logs & Harness metrics
        logs = client.get(f"/v1/runs/{run_id}/logs", headers=_headers(token))
        assert logs.status_code == 200 and len(logs.json()["events"]) > 0
        metrics = client.get("/v1/harness/metrics?project_id=core", headers=_headers(token))
        assert metrics.status_code == 200 and metrics.json()["sample_size"] == 1

        # Harness proposal guarding against gate bypass
        bad_exp = client.post(
            "/v1/experiments",
            json={
                "project_id": "core",
                "hypothesis": "Bypass protection to merge faster",
                "baseline_policy": "v1",
                "candidate_policy": "v2",
                "stop_condition": "none",
                "rollback_policy": "v1",
            },
            headers=_headers(token),
        )
        assert bad_exp.status_code == 403

        # SSE /v1/events with Last-Event-ID resume
        sse_full = client.get("/v1/events?project=core", headers=_headers(token))
        assert sse_full.status_code == 200
        assert "event: snapshot" in sse_full.text
        event_ids = [
            int(line.split(":", 1)[1].strip())
            for line in sse_full.text.splitlines()
            if line.startswith("id:")
        ]
        assert len(event_ids) >= 3
        midpoint = event_ids[len(event_ids) // 2]

        sse_resumed = client.get(
            "/v1/events?project=core",
            headers=_headers(token, last_event_id=str(midpoint)),
        )
        resumed_ids = [
            int(line.split(":", 1)[1].strip())
            for line in sse_resumed.text.splitlines()
            if line.startswith("id:")
        ]
        # First id is snapshot cursor (midpoint), all subsequent event ids are strictly > midpoint
        assert resumed_ids[0] == midpoint
        assert all(eid > midpoint for eid in resumed_ids[1:])
    finally:
        repo.close()
