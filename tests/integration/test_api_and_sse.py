"""Integration tests for the read-only FastAPI `/api/*` surface, SSE stream, and SPA mount."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import httpx
import yaml
from forgecruise.api.app import create_app, create_demo_workspace, create_workspace_app
from forgecruise.config import (
    HandoffMode,
    HostKind,
    PrCreationMode,
    RunnerKind,
    WorkerRole,
    WorkspaceConfig,
    load_config,
    load_workspace_project_context,
    runtime_db_path,
    save_config,
    save_workspace_config,
    specs_root_path,
)
from forgecruise.handoff import GitStateChannel, handoff_worktree_path
from forgecruise.models import (
    DispatchMode,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    NeedsHumanGate,
    RunPhase,
    RunRecord,
    SpecKind,
    compute_spec_sha,
)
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


def test_api_target_branch_filter_and_promotion_spec_views(tmp_path: Path) -> None:
    demo_repo = create_demo_workspace(tmp_path)
    cfg = load_config(demo_repo, apply_overrides=False)
    spec_store = FilesystemSpecStore(specs_root_path(demo_repo, cfg), repo_root=demo_repo)

    # Create two child specs targeting a shared dev branch + a Promotion Spec into main
    child_merged = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="collab-merged-part",
        target_branch="feat/multi-mode-collab",
        base_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.archive_spec(child_merged.id)

    child_ready = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="collab-pending-part",
        target_branch="feat/multi-mode-collab",
        allowed_paths=["app/"],
        spec_review=False,
    )
    spec_store.mark_ready(child_ready.id)

    promo = spec_store.create_promotion_spec(
        promote_from="feat/multi-mode-collab",
        target_branch="main",
    )
    spec_store.mark_ready(promo.id)

    # Add a third child spec AFTER promotion creation (not in depends_on, still drained)
    child_late = spec_store.create_spec(
        kind=SpecKind.PERF,
        slug="collab-late-part",
        target_branch="feat/multi-mode-collab",
        allowed_paths=["app/"],
    )

    main_merged = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="direct-main-fix",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.archive_spec(main_merged.id)

    with RuntimeStore(runtime_db_path(demo_repo)) as store:
        app = create_app(demo_repo, store=store)

        # OpenAPI remains strictly read-only GET endpoints
        schema = app.openapi()
        for route_path, methods_map in schema.get("paths", {}).items():
            assert {m.lower() for m in methods_map} == {"get"}, route_path

        async def _verify_promotion_api() -> None:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                filtered = await client.get(
                    "/api/specs", params={"target_branch": "feat/multi-mode-collab"}
                )
                assert filtered.status_code == 200
                items = filtered.json()
                by_id = {item["id"]: item for item in items}

                # Matches all 3 child specs AND the Promotion Spec promoting that branch
                assert set(by_id.keys()) == {
                    child_merged.id,
                    child_ready.id,
                    child_late.id,
                    promo.id,
                }

                promo_view = by_id[promo.id]
                assert promo_view["promote_from"] == "feat/multi-mode-collab"
                assert promo_view["branch_member_ids"] == sorted(
                    [child_merged.id, child_ready.id, child_late.id]
                )
                assert promo_view["branch_merged_count"] == 1
                assert promo_view["branch_total_count"] == 3
                assert promo_view["pending_branch_specs"] == sorted([child_ready.id, child_late.id])
                # wait_for_branch_specs=True includes late child in unmet_dependencies too
                assert child_ready.id in promo_view["unmet_dependencies"]
                assert child_late.id in promo_view["unmet_dependencies"]
                assert promo_view["landed_on_default_branch"] is False

                # Merged child on non-default branch before Promotion lands -> not landed
                merged_child_view = by_id[child_merged.id]
                assert merged_child_view["promotion_spec_id"] == promo.id
                assert merged_child_view["landed_on_default_branch"] is False

                # Direct main merged spec has landed_on_default_branch == True
                direct_resp = await client.get(f"/api/specs/{main_merged.id}")
                assert direct_resp.status_code == 200
                assert direct_resp.json()["landed_on_default_branch"] is True
                assert direct_resp.json()["promotion_spec_id"] is None

                # Once Promotion Spec merges into main, child_merged lands on default branch
                spec_store.archive_spec(child_ready.id)
                spec_store.archive_spec(child_late.id)
                spec_store.archive_spec(promo.id)

                after_child = await client.get(f"/api/specs/{child_merged.id}")
                assert after_child.status_code == 200
                assert after_child.json()["landed_on_default_branch"] is True

                after_promo = await client.get(f"/api/specs/{promo.id}")
                assert after_promo.status_code == 200
                promo_after = after_promo.json()
                assert promo_after["branch_merged_count"] == 3
                assert promo_after["branch_total_count"] == 3
                assert promo_after["pending_branch_specs"] == []
                assert promo_after["landed_on_default_branch"] is True

        asyncio.run(_verify_promotion_api())


def test_api_surfaces_remote_fc_state_dispatch_failure_read_only(tmp_path: Path) -> None:
    demo_repo = create_demo_workspace(tmp_path)
    cfg = load_config(demo_repo, apply_overrides=False).model_copy(
        update={"handoff_mode": HandoffMode.GIT_STATE}
    )
    save_config(demo_repo, cfg)

    spec_store = FilesystemSpecStore(specs_root_path(demo_repo, cfg), repo_root=demo_repo)
    remote_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="remote-laptop-dispatch-failure",
        target_branch="main",
        allowed_paths=["app/"],
        spec_review=False,
    )
    spec_store.mark_ready(remote_spec.id)
    spec_file = demo_repo / remote_spec.file_path
    spec_before = spec_file.read_text(encoding="utf-8")

    # Push demo_repo to a bare remote, publish a remote Dispatch failure (pr_number=None)
    # from a second clone, and fetch ONLY refs/remotes/origin/fc/state into demo_repo
    # (leaving handoff-worktree unmaterialized to prove GET never mutates Git).
    git_cmd = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]
    bare = tmp_path / "control-plane.git"
    bare.mkdir()
    subprocess.run([*git_cmd, "init", "--bare", "-b", "main"], cwd=bare, check=True)
    remote_url = f"file://{bare}"
    subprocess.run(
        [*git_cmd, "add", ".forgecruise/config.yaml", "specs"], cwd=demo_repo, check=True
    )
    subprocess.run(
        [*git_cmd, "commit", "-m", "chore: track remote handoff test spec"],
        cwd=demo_repo,
        check=True,
    )
    subprocess.run([*git_cmd, "remote", "add", "origin", remote_url], cwd=demo_repo, check=True)
    subprocess.run([*git_cmd, "push", "-u", "origin", "main"], cwd=demo_repo, check=True)

    laptop_clone = tmp_path / "laptop-clone"
    subprocess.run([*git_cmd, "clone", remote_url, str(laptop_clone)], cwd=tmp_path, check=True)
    laptop_channel = GitStateChannel(laptop_clone, single_repo=True)
    laptop_channel.publish_envelope(
        HandoffEnvelope(
            project_id=cfg.project_name,
            spec_id=remote_spec.id,
            spec_sha=compute_spec_sha(remote_spec),
            owner="alice",
            executor_host="macbook-alice",
            stage=HandoffStage.DISPATCH,
            state=HandoffState.NEEDS_HUMAN,
            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            reason="Local Dispatch verification failed after 2 autofix rounds",
            error_excerpt="AssertionError: expected status 200, got 500",
            pr_number=None,
            pr_url=None,
            ade_provider="orca",
            ade_workspace_ref="orca-ws-remote",
        )
    )

    subprocess.run(
        [*git_cmd, "fetch", "origin", "+refs/heads/fc/state:refs/remotes/origin/fc/state"],
        cwd=demo_repo,
        check=True,
    )
    assert not handoff_worktree_path(demo_repo).exists()

    with RuntimeStore(runtime_db_path(demo_repo)) as store:
        app = create_app(demo_repo, store=store)

        # OpenAPI schema remains strictly read-only GET endpoints
        schema = app.openapi()
        for route_path, methods_map in schema.get("paths", {}).items():
            assert {m.lower() for m in methods_map} == {"get"}, route_path

        async def _verify_remote_failure_api() -> None:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                specs_resp = await client.get("/api/specs")
                assert specs_resp.status_code == 200
                by_id = {item["id"]: item for item in specs_resp.json()}
                view = by_id[remote_spec.id]
                assert view["status"] == "needs_human"
                assert view["active_gate"] == "circuit_breaker_tripped"
                assert "Local Dispatch verification failed" in view["gate_reason"]
                assert (
                    view["dispatch_error_excerpt"] == "AssertionError: expected status 200, got 500"
                )
                assert view["executor_host"] == "macbook-alice"
                assert view["handoff_stage"] == "dispatch"
                assert view["handoff_state"] == "needs_human"
                assert view["pr_number"] is None
                assert view["handoff"]["ade_provider"] == "orca"
                assert view["handoff"]["ade_workspace_ref"] == "orca-ws-remote"

                single_resp = await client.get(f"/api/specs/{remote_spec.id}")
                assert single_resp.status_code == 200
                assert single_resp.json()["active_gate"] == "circuit_breaker_tripped"
                assert single_resp.json()["executor_host"] == "macbook-alice"

                overview_resp = await client.get("/api/overview")
                assert overview_resp.status_code == 200
                overview = overview_resp.json()
                assert overview["handoff_mode"] == "git_state"
                assert overview["needs_you_count"] >= 3

        asyncio.run(_verify_remote_failure_api())

    # HTTP GET must never mutate Git worktrees or spec.md on disk
    assert not handoff_worktree_path(demo_repo).exists()
    assert spec_file.read_text(encoding="utf-8") == spec_before


def test_workspace_read_only_api_filters_remote_handoff_and_aggregated_sse(
    tmp_path: Path,
) -> None:
    git_cmd = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]

    # Initialize a multi-project workspace git repo with a bare remote for fc/state testing
    ws = tmp_path / "team-workspace"
    ws.mkdir()
    subprocess.run([*git_cmd, "init", "-b", "main"], cwd=ws, check=True, capture_output=True)
    subprocess.run([*git_cmd, "config", "user.name", "ForgeCruise Test"], cwd=ws, check=True)
    subprocess.run([*git_cmd, "config", "user.email", "test@forgecruise.local"], cwd=ws, check=True)
    save_workspace_config(
        ws,
        WorkspaceConfig(
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            handoff_mode=HandoffMode.GIT_STATE,
        ),
    )

    repo_a = tmp_path / "repo-alpha"
    repo_b = tmp_path / "repo-beta"
    for r in (repo_a, repo_b):
        r.mkdir()

    for proj_id, repo_dir, host_val, runner_val, repo_url in (
        ("alpha", repo_a, "local", "mock", "https://github.com/org/alpha.git"),
        ("beta", repo_b, "local", "codex", "https://gitlab.com/org/beta.git"),
    ):
        p_dir = ws / "projects" / proj_id
        p_dir.mkdir(parents=True)
        (p_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": f"{proj_id}-service",
                    "repo_path": str(repo_dir),
                    "repo_url": repo_url,
                    "host": host_val,
                    "runner": runner_val,
                    "default_branch": "main",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    ctx_a = load_workspace_project_context(ws, "alpha")
    ctx_b = load_workspace_project_context(ws, "beta")
    specs_a = FilesystemSpecStore(ctx_a.specs_root, repo_root=ctx_a.control_root)
    specs_b = FilesystemSpecStore(ctx_b.specs_root, repo_root=ctx_b.control_root)
    specs_a.ensure_dirs()
    specs_b.ensure_dirs()

    s_alpha = specs_a.create_spec(
        kind=SpecKind.FIX,
        slug="alpha-remote-fail",
        owner="alice",
        allowed_paths=["src/"],
        spec_review=False,
    )
    specs_a.mark_ready(s_alpha.id)

    s_beta = specs_b.create_spec(
        kind=SpecKind.FIX,
        slug="beta-active-fix",
        owner="bob",
        allowed_paths=["pkg/"],
        spec_review=False,
    )
    specs_b.mark_ready(s_beta.id)

    s_beta_gate = specs_b.create_spec(
        kind=SpecKind.FEAT,
        slug="beta-feature-gate",
        owner="bob",
        allowed_paths=["pkg/"],
        spec_review=True,
    )
    specs_b.mark_ready(s_beta_gate.id)

    # Seed isolated per-project runs (both using 'run-001' to prove zero collision)
    with RuntimeStore(ctx_a.runtime_db) as st_a, RuntimeStore(ctx_b.runtime_db) as st_b:
        st_a.create_run(
            RunRecord(
                id="run-001",
                spec_id=s_alpha.id,
                phase=RunPhase.MERGED,
                branch_name="fc/alpha-1",
                target_branch="main",
                review_ms=50,
            )
        )
        st_b.create_run(
            RunRecord(
                id="run-001",
                spec_id=s_beta.id,
                phase=RunPhase.CODING,
                branch_name="fc/beta-1",
                target_branch="main",
                coding_ms=120,
            )
        )

    # Commit workspace & push to a bare remote so a laptop clone can publish fc/state envelopes
    (ws / ".gitignore").write_text(".forgecruise/state/\n", encoding="utf-8")
    subprocess.run(
        [*git_cmd, "add", ".gitignore", ".forgecruise/workspace.yaml", "projects"],
        cwd=ws,
        check=True,
    )
    subprocess.run([*git_cmd, "commit", "-m", "chore: init team workspace"], cwd=ws, check=True)

    bare = tmp_path / "team-workspace.git"
    bare.mkdir()
    subprocess.run([*git_cmd, "init", "--bare", "-b", "main"], cwd=bare, check=True)
    remote_url = f"file://{bare}"
    subprocess.run([*git_cmd, "remote", "add", "origin", remote_url], cwd=ws, check=True)
    subprocess.run([*git_cmd, "push", "-u", "origin", "main"], cwd=ws, check=True)

    laptop_clone = tmp_path / "laptop-ws"
    subprocess.run([*git_cmd, "clone", remote_url, str(laptop_clone)], cwd=tmp_path, check=True)
    laptop_channel = GitStateChannel(laptop_clone, single_repo=False)
    laptop_channel.publish_envelope(
        HandoffEnvelope(
            project_id="alpha",
            spec_id=s_alpha.id,
            spec_sha=compute_spec_sha(s_alpha),
            owner="alice",
            executor_host="macbook-alice",
            stage=HandoffStage.DISPATCH,
            state=HandoffState.NEEDS_HUMAN,
            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            reason="Laptop dispatch verify failed",
            error_excerpt="AssertionError: bad payload",
            ade_provider="orca",
            ade_workspace_ref="orca-alpha",
        )
    )
    subprocess.run(
        [*git_cmd, "fetch", "origin", "+refs/heads/fc/state:refs/remotes/origin/fc/state"],
        cwd=ws,
        check=True,
    )

    # create_app(ws) at multi-project workspace root delegates to workspace app cleanly
    ws_app = create_app(ws)

    # Verify zero mutation routes in workspace OpenAPI schema
    schema = ws_app.openapi()
    assert "/api/projects" in schema["paths"]
    for route_path, methods_map in schema["paths"].items():
        assert {m.lower() for m in methods_map} == {"get"}, route_path

    async def _verify_workspace_api() -> None:
        transport = httpx.ASGITransport(app=ws_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. GET /api/projects summary telemetry
            proj_resp = await client.get("/api/projects")
            assert proj_resp.status_code == 200
            projects_by_id = {p["project_id"]: p for p in proj_resp.json()}
            assert set(projects_by_id.keys()) == {"alpha", "beta"}
            assert projects_by_id["alpha"]["specs_count"] == 1
            assert projects_by_id["alpha"]["needs_you_count"] == 1
            assert projects_by_id["alpha"]["active_runs_count"] == 0
            assert projects_by_id["beta"]["specs_count"] == 2
            assert projects_by_id["beta"]["needs_you_count"] == 1
            assert projects_by_id["beta"]["active_runs_count"] == 1

            # 2. Aggregated /api/overview + ?project= & ?owner= filtering
            ov_all = (await client.get("/api/overview")).json()
            assert ov_all["workspace_mode"] == "multi_project"
            assert ov_all["needs_you_count"] == 2
            assert ov_all["active_runs_count"] == 1
            latest_id = ov_all["latest_event_id"]

            ov_alice = (await client.get("/api/overview", params={"owner": "alice"})).json()
            assert ov_alice["needs_you_count"] == 1
            assert ov_alice["active_runs_count"] == 0

            ov_beta = (await client.get("/api/overview", params={"project": "beta"})).json()
            assert ov_beta["project_name"] == "beta-service"
            assert ov_beta["active_runs_count"] == 1

            # Unknown project returns 404
            missing_proj = await client.get("/api/overview", params={"project": "nope"})
            assert missing_proj.status_code == 404

            # 3. /api/specs across projects with project_id + remote Dispatch failure
            all_specs = (await client.get("/api/specs")).json()
            assert len(all_specs) == 3
            alpha_view = next(item for item in all_specs if item["project_id"] == "alpha")
            assert alpha_view["active_gate"] == "circuit_breaker_tripped"
            assert alpha_view["executor_host"] == "macbook-alice"
            assert alpha_view["dispatch_error_excerpt"] == "AssertionError: bad payload"
            assert alpha_view["handoff"]["ade_provider"] == "orca"

            beta_specs = (await client.get("/api/specs", params={"project": "beta"})).json()
            assert len(beta_specs) == 2
            assert all(s["project_id"] == "beta" and s["owner"] == "bob" for s in beta_specs)

            # 4. /api/runs + /api/runs/{run_id}?project= disambiguates shared run-001
            all_runs = (await client.get("/api/runs")).json()
            assert len(all_runs) == 2
            assert {r["project_id"] for r in all_runs} == {"alpha", "beta"}

            run_b = (await client.get("/api/runs/run-001", params={"project": "beta"})).json()
            assert run_b["project_id"] == "beta"
            assert run_b["spec_id"] == s_beta.id

            # 5. /api/harness respects project & owner filters
            h_all = (await client.get("/api/harness")).json()
            assert h_all["telemetry"]["total_runs"] == 2
            h_alice = (await client.get("/api/harness", params={"owner": "alice"})).json()
            assert h_alice["telemetry"]["total_runs"] == 1

            # 6. Aggregated SSE streams BOTH cross-project WAL events AND live fc/state updates
            async def _emit_wal_and_handoff() -> None:
                await asyncio.sleep(0.05)
                with RuntimeStore(ctx_b.runtime_db) as st_b_live:
                    st_b_live.append_event(
                        "spec.updated",
                        "Beta live WAL update",
                        spec_id=s_beta.id,
                    )
                await asyncio.sleep(0.05)
                laptop_channel.publish_envelope(
                    HandoffEnvelope(
                        project_id="alpha",
                        spec_id=s_alpha.id,
                        spec_sha=compute_spec_sha(s_alpha),
                        owner="alice",
                        executor_host="macbook-alice",
                        stage=HandoffStage.HANDOFF,
                        state=HandoffState.READY_FOR_CONVERGE,
                        reason="Laptop dispatch ready for converge",
                    )
                )
                subprocess.run(
                    [
                        *git_cmd,
                        "fetch",
                        "origin",
                        "+refs/heads/fc/state:refs/remotes/origin/fc/state",
                    ],
                    cwd=ws,
                    check=True,
                )

            emitter = asyncio.create_task(_emit_wal_and_handoff())
            chunks: list[str] = []
            async with client.stream(
                "GET", f"/api/events?since_id={latest_id}&max_events=2"
            ) as sse_resp:
                assert sse_resp.status_code == 200
                async for line in sse_resp.aiter_lines():
                    chunks.append(line)
            await emitter

            joined = "\n".join(chunks)
            assert "Beta live WAL update" in joined
            assert "event: handoff.updated" in joined
            assert "Laptop dispatch ready for converge" in joined

    asyncio.run(_verify_workspace_api())

    # Strictly read-only: handoff-worktree was never created by HTTP GETs
    assert not handoff_worktree_path(ws).exists()

    # Direct create_workspace_app call works identically
    direct_app = create_workspace_app(ws)
    assert direct_app.state.workspace_mode == "multi_project"


def test_batched_spec_views_lightweight_projections_run_filters_and_resolved_harness(
    tmp_path: Path,
) -> None:
    demo_repo = create_demo_workspace(tmp_path)
    cfg = load_config(demo_repo, apply_overrides=False)
    spec_store = FilesystemSpecStore(specs_root_path(demo_repo, cfg), repo_root=demo_repo)

    # Create additional specs including a previously tripped Spec that has now merged/archived
    tripped_then_merged = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="tripped-then-merged",
        title="Recovered retry spec that later merged",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.archive_spec(tripped_then_merged.id)

    dependent_spec = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="depends-on-archived-spec",
        title="Feature depending on archived spec",
        target_branch="main",
        depends_on=[tripped_then_merged.id],
        allowed_paths=["app/"],
        spec_review=False,
    )
    spec_store.mark_ready(dependent_spec.id)

    # Create 10 more specs to verify O(1) SQLite query count in build_spec_views
    for idx in range(10):
        spec_store.create_spec(
            kind=SpecKind.FIX,
            slug=f"scale-spec-{idx:02d}",
            title=f"Scale check spec {idx}",
            target_branch="main",
            allowed_paths=["app/"],
        )

    with RuntimeStore(runtime_db_path(demo_repo)) as store:
        all_specs = spec_store.list_specs(include_archived=True)
        store.sync_specs(all_specs)

        # Record 2 historical runs on tripped_then_merged (1 tripped circuit breaker, then 1 merged)
        store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=tripped_then_merged.id,
                phase=RunPhase.NEEDS_HUMAN,
                branch_name=f"fc/{tripped_then_merged.id}",
                target_branch="main",
                autofix_round=2,
                needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                status_reason=(
                    "Verification failed after 2 autofix rounds. See details below.\n"
                    "FAILED tests/test_core.py::test_status"
                ),
                started_at="2026-12-23T01:00:00Z",
                updated_at="2026-12-23T01:05:00Z",
            )
        )
        merged_retry_run = store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=tripped_then_merged.id,
                phase=RunPhase.MERGED,
                branch_name=f"fc/{tripped_then_merged.id}",
                target_branch="main",
                autofix_round=0,
                started_at="2026-12-23T02:00:00Z",
                updated_at="2099-01-01T00:00:00Z",
            )
        )
        # Record 2 transient live runs
        live_coding = store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=dependent_spec.id,
                phase=RunPhase.CODING,
                branch_name=f"fc/{dependent_spec.id}",
                target_branch="main",
                started_at="2026-12-23T03:00:00Z",
                updated_at="2026-12-23T03:01:00Z",
            )
        )
        live_review = store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=dependent_spec.id,
                phase=RunPhase.IN_REVIEW,
                branch_name=f"fc/{dependent_spec.id}",
                target_branch="main",
                started_at="2026-12-23T04:00:00Z",
                updated_at="2026-12-23T04:01:00Z",
            )
        )

        # 1. Verify RuntimeStore.build_spec_views executes O(1) SQLite queries (zero N+1)
        executed_sql: list[str] = []
        store._conn.set_trace_callback(executed_sql.append)
        try:
            compact_views = store.build_spec_views(all_specs, include_body=False)
        finally:
            store._conn.set_trace_callback(None)

        assert len(all_specs) >= 15
        assert len(executed_sql) <= 2, f"Expected O(1) SQL queries, saw {len(executed_sql)}"
        assert all(v.body_markdown == "" for v in compact_views)

        compact_by_id = {v.id: v for v in compact_views}
        tm_view = compact_by_id[tripped_then_merged.id]
        assert tm_view.runs_count == 2
        assert tm_view.latest_run_id == merged_retry_run.id
        assert tm_view.latest_run_started_at == "2026-12-23T02:00:00Z"
        assert tm_view.updated_at == "2099-01-01T00:00:00Z"

        # 2. Verify HTTP API endpoints & strictly read-only OpenAPI schema
        app = create_app(demo_repo, store=store)
        schema = app.openapi()
        for route_path, methods_map in schema.get("paths", {}).items():
            assert {m.lower() for m in methods_map} == {"get"}, route_path

        async def _verify_api_extensions() -> None:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                # Lightweight list projection: include_body=false & include_archived=false
                full_specs = (await client.get("/api/specs")).json()
                assert any(s["archived"] for s in full_specs)
                assert any(s["body_markdown"] for s in full_specs)

                slim_specs = (
                    await client.get(
                        "/api/specs",
                        params={"include_body": "false", "include_archived": "false"},
                    )
                ).json()
                assert len(slim_specs) < len(full_specs)
                assert all(not s["archived"] for s in slim_specs)
                assert all(s["body_markdown"] == "" for s in slim_specs)

                # Dependency on archived spec remains satisfied even when include_archived=false
                dep_item = next(s for s in slim_specs if s["id"] == dependent_spec.id)
                assert dep_item["unmet_dependencies"] == []
                assert dep_item["runs_count"] == 2
                assert dep_item["latest_run_started_at"] == "2026-12-23T04:00:00Z"
                assert dep_item["updated_at"] is not None

                # Single-spec GET always returns full markdown body (even for archived specs)
                single_dep = (await client.get(f"/api/specs/{dependent_spec.id}")).json()
                assert single_dep["body_markdown"].strip() != ""
                single_archived = (await client.get(f"/api/specs/{tripped_then_merged.id}")).json()
                assert single_archived["archived"] is True
                assert single_archived["body_markdown"].strip() != ""
                assert single_archived["runs_count"] == 2
                assert single_archived["updated_at"] == "2099-01-01T00:00:00Z"

                # GET /api/runs?phase=live&limit=...
                live_runs = (
                    await client.get("/api/runs", params={"phase": "live", "limit": 10})
                ).json()
                assert [r["id"] for r in live_runs] == [live_review.id, live_coding.id]

                limited_live = (
                    await client.get("/api/runs", params={"phase": "live", "limit": 1})
                ).json()
                assert [r["id"] for r in limited_live] == [live_review.id]

                multi_phase = (
                    await client.get(
                        "/api/runs", params={"phase": "merged,needs_human", "limit": 3}
                    )
                ).json()
                assert len(multi_phase) == 3
                assert all(r["phase"] in {"merged", "needs_human"} for r in multi_phase)

                # Invalid phase values and out-of-range limits rejected cleanly with 422
                bad_phase = await client.get("/api/runs", params={"phase": "not_a_phase"})
                assert bad_phase.status_code == 422
                bad_combo = await client.get("/api/runs", params={"phase": "live,bogus"})
                assert bad_combo.status_code == 422
                bad_limit = await client.get("/api/runs", params={"limit": 0})
                assert bad_limit.status_code == 422

                # GET /api/harness reports active_runs, sample_title, and resolved suggestions
                harness = (await client.get("/api/harness")).json()
                telemetry = harness["telemetry"]
                assert telemetry["active_runs"] == 2
                assert (
                    telemetry["merged_runs"]
                    + telemetry["active_runs"]
                    + telemetry["needs_human_runs"]
                    + telemetry["aborted_runs"]
                    == telemetry["total_runs"]
                )
                assert all(c["sample_title"] for c in harness["clusters"])
                verify_cluster = next(
                    c for c in harness["clusters"] if c["cluster_key"] == "gate:verify_exhausted"
                )
                assert (
                    verify_cluster["sample_title"] == "Verification failed after 2 autofix rounds."
                )

                # Convergence alert for tripped_then_merged is marked resolved=True
                conv_sug = next(s for s in harness["suggestions"] if s["category"] == "convergence")
                assert conv_sug["resolved"] is True
                assert conv_sug["severity"] == "low"

                # Boundary alert for still-paused demo spec remains resolved=False
                boundary_sug = next(
                    s for s in harness["suggestions"] if s["category"] == "boundary"
                )
                assert boundary_sug["resolved"] is False

        asyncio.run(_verify_api_extensions())
