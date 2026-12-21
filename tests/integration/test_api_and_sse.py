"""Integration tests for the read-only FastAPI `/api/*` surface, SSE stream, and SPA mount."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
from forgecruise.api.app import create_app, create_demo_workspace
from forgecruise.config import runtime_db_path
from forgecruise.store import RuntimeStore


def test_openapi_schema_registers_zero_mutation_routes(tmp_path: Path) -> None:
    demo_repo = create_demo_workspace(tmp_path)
    with RuntimeStore(runtime_db_path(demo_repo)) as store:
        app = create_app(demo_repo, store=store)
        schema = app.openapi()
        paths = schema.get("paths", {})
        assert paths, "Expected /api/* routes in OpenAPI schema"

        forbidden_methods = {"post", "put", "patch", "delete"}
        for route_path, methods_map in paths.items():
            assert route_path.startswith("/api/"), f"Unexpected schema route {route_path}"
            present_methods = {m.lower() for m in methods_map}
            overlap = present_methods & forbidden_methods
            assert not overlap, f"Route {route_path} registered forbidden methods: {overlap}"
            assert present_methods == {"get"}


def test_read_only_api_endpoints_sse_streaming_and_static_spa(tmp_path: Path) -> None:
    demo_repo = create_demo_workspace(tmp_path)
    dist_dir = tmp_path / "web-dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text(
        "<!doctype html><title>ForgeCruise Console</title>", encoding="utf-8"
    )
    (dist_dir / "assets" / "app.js").write_text("console.log('ready');", encoding="utf-8")

    with RuntimeStore(runtime_db_path(demo_repo)) as store:
        app = create_app(demo_repo, store=store, web_dist_dir=dist_dir)

        async def _exercise_api() -> None:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                health = await client.get("/api/health")
                assert health.status_code == 200
                assert health.json()["status"] == "ok"

                overview = await client.get("/api/overview")
                assert overview.status_code == 200
                ov_data = overview.json()
                assert ov_data["project_name"] == "forgecruise-demo"
                assert ov_data["needs_you_count"] >= 2

                specs_resp = await client.get("/api/specs")
                assert specs_resp.status_code == 200
                specs_list = specs_resp.json()
                assert len(specs_list) >= 5

                first_spec_id = specs_list[0]["id"]
                single_spec = await client.get(f"/api/specs/{first_spec_id}")
                assert single_spec.status_code == 200
                assert single_spec.json()["id"] == first_spec_id

                missing_spec = await client.get("/api/specs/FEAT-999")
                assert missing_spec.status_code == 404

                runs_resp = await client.get("/api/runs")
                assert runs_resp.status_code == 200
                runs_list = runs_resp.json()
                assert len(runs_list) >= 3

                run_detail = await client.get(f"/api/runs/{runs_list[0]['id']}")
                assert run_detail.status_code == 200
                assert "steps" in run_detail.json()

                harness_resp = await client.get("/api/harness")
                assert harness_resp.status_code == 200
                harness_data = harness_resp.json()
                assert harness_data["telemetry"]["total_runs"] >= 3
                assert len(harness_data["lessons"]) >= 2
                assert len(harness_data["suggestions"]) >= 1

                # Static SPA serving check
                spa_root = await client.get("/")
                assert spa_root.status_code == 200
                assert "ForgeCruise Console" in spa_root.text

                spa_asset = await client.get("/assets/app.js")
                assert spa_asset.status_code == 200
                assert "console.log" in spa_asset.text

                # SSE live streaming check: subscribe from latest_event_id and emit a live event
                latest_id = store.latest_event_id()

                async def _emit_soon() -> None:
                    await asyncio.sleep(0.05)
                    store.append_event(
                        "spec.updated",
                        "Live SSE test broadcast",
                        spec_id=first_spec_id,
                    )

                emitter = asyncio.create_task(_emit_soon())
                chunks: list[str] = []
                async with client.stream(
                    "GET", f"/api/events?since_id={latest_id}&max_events=1"
                ) as sse_resp:
                    assert sse_resp.status_code == 200
                    assert "text/event-stream" in sse_resp.headers["content-type"]
                    async for line in sse_resp.aiter_lines():
                        chunks.append(line)
                await emitter

                joined = "\n".join(chunks)
                assert "event: spec.updated" in joined
                assert "Live SSE test broadcast" in joined

        asyncio.run(_exercise_api())
