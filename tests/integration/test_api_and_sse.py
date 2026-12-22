"""Integration tests for the read-only FastAPI `/api/*` surface, SSE stream, and SPA mount."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
from forgecruise.api.app import create_app, create_demo_workspace
from forgecruise.config import (
    HandoffMode,
    PrCreationMode,
    WorkerRole,
    load_config,
    runtime_db_path,
    save_config,
    specs_root_path,
)
from forgecruise.models import DispatchMode, RunPhase, RunRecord, SpecKind
from forgecruise.specs import FilesystemSpecStore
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


def test_api_overview_routing_fields_and_owner_query_filters(tmp_path: Path) -> None:
    demo_repo = create_demo_workspace(tmp_path)
    cfg = load_config(demo_repo, apply_overrides=False).model_copy(
        update={
            "worker_role": WorkerRole.DISPATCH,
            "handoff_mode": HandoffMode.GIT_STATE,
            "pr_creation_mode": PrCreationMode.SHARED_BOT,
            "default_dispatch_mode": DispatchMode.LOCAL,
        }
    )
    save_config(demo_repo, cfg)

    spec_store = FilesystemSpecStore(specs_root_path(demo_repo, cfg), repo_root=demo_repo)
    alice_spec = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="alice-owned-feature",
        owner="alice",
        reviewers=["bob"],
        dispatch_mode=DispatchMode.LOCAL,
        allowed_paths=["app/"],
    )
    bob_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="bob-owned-fix",
        owner="bob",
        dispatch_mode=DispatchMode.SHARED,
        allowed_paths=["app/"],
    )

    with RuntimeStore(runtime_db_path(demo_repo)) as store:
        store.sync_specs(spec_store.list_specs(include_archived=True))
        alice_run = store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=alice_spec.id,
                phase=RunPhase.NEEDS_HUMAN,
                branch_name=f"fc/{alice_spec.id}-alice",
                target_branch="main",
            )
        )
        bob_run = store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=bob_spec.id,
                phase=RunPhase.MERGED,
                branch_name=f"fc/{bob_spec.id}-bob",
                target_branch="main",
            )
        )

        app = create_app(demo_repo, store=store)

        async def _verify_filters() -> None:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                overview = await client.get("/api/overview")
                assert overview.status_code == 200
                ov = overview.json()
                assert ov["worker_role"] == "dispatch"
                assert ov["handoff_mode"] == "git_state"
                assert ov["pr_creation_mode"] == "shared_bot"
                assert ov["default_dispatch_mode"] == "local"

                # Case-insensitive owner filter on /api/specs
                alice_specs_resp = await client.get("/api/specs", params={"owner": "Alice"})
                assert alice_specs_resp.status_code == 200
                alice_specs = alice_specs_resp.json()
                assert [s["id"] for s in alice_specs] == [alice_spec.id]
                assert alice_specs[0]["owner"] == "alice"
                assert alice_specs[0]["reviewers"] == ["bob"]
                assert alice_specs[0]["dispatch_mode"] == "local"

                nobody_specs = await client.get("/api/specs", params={"owner": "nobody"})
                assert nobody_specs.status_code == 200
                assert nobody_specs.json() == []

                # Owner filter on /api/runs
                alice_runs_resp = await client.get("/api/runs", params={"owner": "alice"})
                assert alice_runs_resp.status_code == 200
                assert [r["id"] for r in alice_runs_resp.json()] == [alice_run.id]

                bob_runs_resp = await client.get("/api/runs", params={"owner": "bob"})
                assert bob_runs_resp.status_code == 200
                assert [r["id"] for r in bob_runs_resp.json()] == [bob_run.id]

                # Combined spec_id + owner mismatch returns empty list
                mismatch_resp = await client.get(
                    "/api/runs", params={"spec_id": alice_spec.id, "owner": "bob"}
                )
                assert mismatch_resp.status_code == 200
                assert mismatch_resp.json() == []

                # Combined spec_id + matching owner returns alice's run
                match_resp = await client.get(
                    "/api/runs", params={"spec_id": alice_spec.id, "owner": "alice"}
                )
                assert match_resp.status_code == 200
                assert [r["id"] for r in match_resp.json()] == [alice_run.id]

        asyncio.run(_verify_filters())
