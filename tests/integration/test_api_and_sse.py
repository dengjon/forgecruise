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
        from forgecruise.models import StepKind, StepStatus, TimelineStep

        tripped_run = store.create_run(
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
        store.add_step(
            TimelineStep(
                id=f"{tripped_run.id}-step-verify",
                run_id=tripped_run.id,
                round_num=2,
                kind=StepKind.VERIFY,
                status=StepStatus.FAILED,
                summary="pytest failed",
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

        # 1. Verify projections.build_spec_views executes O(1) SQLite queries (zero N+1)
        from forgecruise.projections import build_spec_views

        executed_sql: list[str] = []
        store._conn.set_trace_callback(executed_sql.append)
        try:
            compact_views = build_spec_views(store, all_specs, include_body=False)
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
                    c
                    for c in harness["clusters"]
                    if c["cluster_key"] == "gate:circuit_breaker:verify"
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


def test_readonly_sqlite_authorizer_missing_stale_db_and_redaction(tmp_path: Path) -> None:
    """Prove zero SQLite writes/DDL across all routes, missing/stale DB handling, and redaction."""
    import sqlite3

    from fastapi.testclient import TestClient
    from forgecruise.config import ProjectConfig, save_config
    from forgecruise.models import StepKind, StepStatus, TimelineStep

    # 1. Missing DB is never created on startup, GET routes, or SSE; static Specs still served
    fresh_repo = tmp_path / "missing-db-repo"
    fresh_repo.mkdir()
    save_config(
        fresh_repo,
        ProjectConfig(
            project_name="missing-db-demo",
            repo_url="https://bot:ghp_SuperSecretToken123456@github.com/org/repo.git",
            default_branch="main",
        ),
    )
    fresh_specs = FilesystemSpecStore(fresh_repo / "specs", repo_root=fresh_repo)
    fresh_specs.ensure_dirs()
    created_spec = fresh_specs.create_spec(
        kind=SpecKind.FIX,
        slug="static-only",
        title="Static spec with missing DB",
        target_branch="main",
        allowed_paths=["app/"],
    )
    missing_db_path = runtime_db_path(fresh_repo)
    assert not missing_db_path.exists()

    app_missing = create_app(fresh_repo, web_dist_dir=tmp_path / "no-dist")
    with TestClient(app_missing) as client:
        ov = client.get("/api/overview")
        assert ov.status_code == 200
        ov_data = ov.json()
        assert ov_data["runtime_status"] == "missing"
        assert "ghp_SuperSecretToken123456" not in (ov_data["repo_url"] or "")
        assert "[REDACTED]" in (ov_data["repo_url"] or "")

        specs_res = client.get("/api/specs")
        assert specs_res.status_code == 200
        assert [s["id"] for s in specs_res.json()] == [created_spec.id]

        assert client.get("/api/runs").json() == []
        assert client.get("/api/harness").status_code == 200
        # Both /api and /api/ return 404 JSON
        assert client.get("/api").status_code == 404
        assert client.get("/api/").status_code == 404

    assert not missing_db_path.exists(), "Read-only API must never create a missing SQLite DB"

    # Also verify /api and /api/ return 404 JSON even when SPA dist/index.html exists
    spa_dist = tmp_path / "spa-dist"
    spa_dist.mkdir()
    (spa_dist / "index.html").write_text("<html><body>SPA</body></html>", encoding="utf-8")
    app_spa = create_app(fresh_repo, web_dist_dir=spa_dist)
    with TestClient(app_spa) as client:
        assert client.get("/").status_code == 200
        assert "SPA" in client.get("/").text
        r_no_slash = client.get("/api")
        r_slash = client.get("/api/")
        assert r_no_slash.status_code == 404
        assert r_slash.status_code == 404
        assert r_no_slash.headers["content-type"].startswith("application/json")
        assert r_slash.headers["content-type"].startswith("application/json")

    # 2. Stale schema DB (PRAGMA user_version = 1) reports migration_required without mutating
    stale_repo = tmp_path / "stale-db-repo"
    stale_repo.mkdir()
    save_config(stale_repo, ProjectConfig(project_name="stale-db-demo", default_branch="main"))
    FilesystemSpecStore(stale_repo / "specs", repo_root=stale_repo).ensure_dirs()
    stale_db = runtime_db_path(stale_repo)
    stale_db.parent.mkdir(parents=True, exist_ok=True)
    raw_conn = sqlite3.connect(str(stale_db))
    raw_conn.execute("PRAGMA user_version = 1;")
    raw_conn.commit()
    raw_conn.close()

    app_stale = create_app(stale_repo, web_dist_dir=tmp_path / "no-dist")
    with TestClient(app_stale) as client:
        ov_stale = client.get("/api/overview").json()
        assert ov_stale["runtime_status"] == "migration_required"
        assert any("schema v1" in w for w in ov_stale["runtime_warnings"])
    verify_conn = sqlite3.connect(str(stale_db))
    assert verify_conn.execute("PRAGMA user_version;").fetchone()[0] == 1
    verify_conn.close()

    # 3. SQLite authorizer + trace proves ZERO write/DDL statements across startup, GET, SSE, exit
    demo_repo = create_demo_workspace(tmp_path / "ro-audit")
    secret_gh = "ghp_LeakedRuntimeSecret9876543210"
    secret_bearer = "Bearer super-secret-jwt-payload-999"
    with RuntimeStore(runtime_db_path(demo_repo)) as writer:
        writer.add_step(
            TimelineStep(
                id="run-001-secret-step",
                run_id="run-001",
                round_num=0,
                kind=StepKind.VERIFY,
                status=StepStatus.FAILED,
                summary=f"Auth failed with {secret_bearer}",
                output_excerpt=f"token={secret_gh}",
                diff_excerpt=f"+API_KEY = '{secret_gh}'",
            )
        )
        writer.append_event(
            "run.failed",
            f"Push failed with {secret_gh}",
            spec_id="FIX-001",
            payload={"detail": secret_bearer},
        )

    ro_store = RuntimeStore(runtime_db_path(demo_repo), read_only=True)
    disallowed_actions = {
        sqlite3.SQLITE_INSERT,
        sqlite3.SQLITE_UPDATE,
        sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_CREATE_TABLE,
        sqlite3.SQLITE_CREATE_INDEX,
        sqlite3.SQLITE_CREATE_TRIGGER,
        sqlite3.SQLITE_CREATE_VIEW,
        sqlite3.SQLITE_DROP_TABLE,
        sqlite3.SQLITE_DROP_INDEX,
        sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_REINDEX,
    }
    write_attempts: list[tuple[int, str | None, str | None]] = []
    traced_sql: list[str] = []

    def _ro_authorizer(
        action: int,
        arg1: str | None,
        arg2: str | None,
        _db: str | None,
        _trigger: str | None,
    ) -> int:
        if action in disallowed_actions:
            write_attempts.append((action, arg1, arg2))
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_PRAGMA and arg1 and arg2 is not None:
            write_attempts.append((action, arg1, arg2))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    ro_store._conn.set_authorizer(_ro_authorizer)
    ro_store._conn.set_trace_callback(traced_sql.append)
    try:
        app_ro = create_app(demo_repo, store=ro_store, web_dist_dir=tmp_path / "no-dist")
        with TestClient(app_ro) as client:
            assert client.get("/api/health").status_code == 200
            assert client.get("/api/projects").status_code == 200
            assert client.get("/api/overview").status_code == 200
            assert client.get("/api/specs").status_code == 200
            assert client.get("/api/specs/FIX-001").status_code == 200
            assert client.get("/api/runs").status_code == 200
            run_detail = client.get("/api/runs/run-001")
            assert run_detail.status_code == 200
            assert secret_gh not in run_detail.text
            assert secret_bearer not in run_detail.text
            assert "[REDACTED]" in run_detail.text
            assert client.get("/api/harness").status_code == 200

            with client.stream("GET", "/api/events", params={"since_id": 0, "max_events": 1}) as s:
                sse_body = "".join(s.iter_text())
            assert secret_gh not in sse_body
            assert secret_bearer not in sse_body

            # External writer advances WAL while RO server is open; RO server observes new event
            with RuntimeStore(runtime_db_path(demo_repo)) as ext_writer:
                ext_ev = ext_writer.append_event(
                    "spec.updated",
                    f"External write with {secret_gh}",
                    spec_id="FIX-001",
                )
            app_ro.state.runtime.poll_once()
            with client.stream(
                "GET",
                "/api/events",
                params={"since_id": ext_ev.id - 1, "max_events": 1},
            ) as s2:
                sse_ext = "".join(s2.iter_text())
            assert "spec.updated" in sse_ext
            assert secret_gh not in sse_ext
            assert "[REDACTED]" in sse_ext

        assert write_attempts == [], f"Unexpected SQLite write/DDL attempts: {write_attempts}"
        assert traced_sql, "Expected read queries to be traced"
        for sql in traced_sql:
            upper = sql.strip().upper()
            assert not upper.startswith(
                ("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP")
            ), f"Disallowed mutating SQL on read-only API: {sql}"
    finally:
        ro_store._conn.set_trace_callback(None)
        ro_store._conn.set_authorizer(None)
        ro_store.close()


def test_sse_barrier_responsiveness_resets_backpressure_and_shutdown(tmp_path: Path) -> None:
    """Deterministic SSE tests: poller barrier, epoch/eviction resets, backpressure, cap, drain."""
    import threading

    from fastapi.testclient import TestClient
    from forgecruise.config import ProjectConfig, save_config

    repo = tmp_path / "sse-contract-repo"
    repo.mkdir()
    save_config(repo, ProjectConfig(project_name="sse-demo", default_branch="main"))
    FilesystemSpecStore(repo / "specs", repo_root=repo).ensure_dirs()
    db_file = runtime_db_path(repo)
    with RuntimeStore(db_file) as writer:
        for idx in range(1, 6):
            writer.append_event("run.step", f"Seed event {idx}", spec_id="FIX-001")

    # 1. Poller barrier proves /api/health and /api/overview NEVER block behind a stalled poller
    entered = threading.Event()
    release = threading.Event()

    def _blocking_poll_hook() -> None:
        entered.set()
        release.wait(timeout=5.0)

    app_barrier = create_app(
        repo,
        web_dist_dir=tmp_path / "no-dist",
        poll_interval_sec=0.05,
        max_buffer=3,
        max_clients=2,
        queue_maxsize=2,
    )
    app_barrier.state.runtime.poll_hook = _blocking_poll_hook
    try:
        with TestClient(app_barrier) as client:
            assert entered.wait(timeout=2.0), "Background poller thread did not enter poll_hook"
            # While poller thread is deterministically blocked on `release`, HTTP routes respond!
            health = client.get("/api/health")
            assert health.status_code == 200
            assert health.json()["event_epoch"] == app_barrier.state.runtime.epoch
            ov = client.get("/api/overview")
            assert ov.status_code == 200
            release.set()
    finally:
        release.set()

    # 2. Epoch mismatch (including post-restart smaller IDs), Last-Event-ID precedence,
    #    evicted history reset, snapshot-to-stream boundary, and max-client cap
    app_a = create_app(
        repo,
        web_dist_dir=tmp_path / "no-dist",
        poll_interval_sec=0.05,
        max_buffer=3,
        max_clients=1,
        queue_maxsize=2,
    )
    app_a.state.runtime.poll_once()
    epoch_a = app_a.state.runtime.epoch

    async def _verify_sse_contracts() -> None:
        transport = httpx.ASGITransport(app=app_a)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Post-restart stale epoch with SMALLER ID (`old_epoch:1` < tip 5) -> reset!
            async with client.stream(
                "GET",
                "/api/events",
                params={"since_id": 4, "max_events": 1},
                headers={"Last-Event-ID": "deadbeef1234:1"},
            ) as resp:
                body = (await resp.aread()).decode("utf-8")
            assert "event: reset" in body
            assert '"reason":"epoch_mismatch"' in body
            assert f"id: {epoch_a}:5" in body

            # Evicted history reset: max_buffer=3 retained [3, 4, 5], evicted [1, 2];
            # cursor=1 triggers history_evicted reset.
            async with client.stream(
                "GET",
                "/api/events",
                params={"since_id": 1, "epoch": epoch_a, "max_events": 1},
            ) as resp_evict:
                evict_body = (await resp_evict.aread()).decode("utf-8")
            assert "event: reset" in evict_body
            assert '"reason":"history_evicted"' in evict_body

            # Last-Event-ID takes precedence over since_id (header=4 beats query since_id=1)
            async with client.stream(
                "GET",
                "/api/events",
                params={"since_id": 1, "max_events": 1},
                headers={"Last-Event-ID": f"{epoch_a}:4"},
            ) as resp_prec:
                prec_body = (await resp_prec.aread()).decode("utf-8")
            assert "event: run.step" in prec_body
            assert f"id: {epoch_a}:5" in prec_body

            # Snapshot-to-stream boundary: overview watermark -> external write -> live event
            ov = (await client.get("/api/overview")).json()
            assert ov["latest_event_id"] == 5
            assert ov["event_epoch"] == epoch_a

            with RuntimeStore(db_file) as writer:
                writer.append_event("run.completed", "Boundary event 6", spec_id="FIX-001")

            async with client.stream(
                "GET",
                "/api/events",
                params={
                    "since_id": ov["latest_event_id"],
                    "epoch": ov["event_epoch"],
                    "max_events": 1,
                },
            ) as resp_live:
                boundary_body = (await resp_live.aread()).decode("utf-8")
            assert "event: run.completed" in boundary_body
            assert "Boundary event 6" in boundary_body

            # Disconnect cleanup leaves 0 active subscribers
            assert app_a.state.runtime.active_client_count() == 0

            # Max-client cap (max_clients=1): second concurrent client receives 503
            loop = asyncio.get_running_loop()
            tok, _sub, _backlog, _need_reset, _reason, _tip = app_a.state.runtime.register_client(
                loop=loop,
                client_epoch=epoch_a,
                cursor_seq=6,
                malformed_cursor=False,
            )
            try:
                cap_resp = await client.get("/api/events", params={"since_id": 6})
                assert cap_resp.status_code == 503
            finally:
                app_a.state.runtime.unregister_client(tok)
            assert app_a.state.runtime.active_client_count() == 0

    try:
        asyncio.run(_verify_sse_contracts())
    finally:
        app_a.state.runtime.close()

    # 3. Slow-client backpressure coalesces to `slow_client_overflow` reset without stalling fast
    #    clients, and `runtime.close()` drains active client queues cleanly
    app_bp = create_app(
        repo,
        web_dist_dir=tmp_path / "no-dist",
        poll_interval_sec=0.5,
        max_buffer=50,
        max_clients=4,
        queue_maxsize=2,
    )
    app_bp.state.runtime.poll_once()

    async def _verify_backpressure_and_shutdown() -> None:
        rt = app_bp.state.runtime
        loop = asyncio.get_running_loop()
        slow_tok, slow_sub, *_ = rt.register_client(
            loop=loop, client_epoch=rt.epoch, cursor_seq=6, malformed_cursor=False
        )
        fast_tok, fast_sub, *_ = rt.register_client(
            loop=loop, client_epoch=rt.epoch, cursor_seq=6, malformed_cursor=False
        )
        try:
            fast_received: list[int] = []

            async def _drain_fast() -> None:
                while len(fast_received) < 5:
                    item = await asyncio.wait_for(fast_sub.queue.get(), timeout=2.0)
                    fast_received.append(item.event.id)

            fast_task = asyncio.create_task(_drain_fast())
            # Publish 5 events incrementally while fast client drains and slow client never reads
            with RuntimeStore(db_file) as writer:
                for n in range(7, 12):
                    writer.append_event("run.step", f"Burst {n}", spec_id="FIX-001")
                    rt.poll_once()
                    await asyncio.sleep(0.01)

            # Fast client receives all 5 events cleanly without overflow
            await fast_task
            assert len(fast_received) == 5
            assert fast_sub.overflowed is False

            # Slow client coalesced to reset sentinel (queue never grew past maxsize=2)
            assert slow_sub.overflowed is True
            slow_item = await asyncio.wait_for(slow_sub.queue.get(), timeout=1.0)
            from forgecruise.api.app import _RESET_SENTINEL, _SHUTDOWN_SENTINEL

            assert slow_item is _RESET_SENTINEL

            # Clean shutdown delivers shutdown sentinel so client generators exit promptly
            rt.close()
            await asyncio.sleep(0.05)
            fast_end = await asyncio.wait_for(fast_sub.queue.get(), timeout=1.0)
            assert fast_end is _SHUTDOWN_SENTINEL
        finally:
            rt.unregister_client(slow_tok)
            rt.unregister_client(fast_tok)

    asyncio.run(_verify_backpressure_and_shutdown())


def test_workspace_single_project_corruption_isolation_run_ordering_and_deleted_spec(
    tmp_path: Path,
) -> None:
    """Broken DB in one project isolates siblings; runs sort numerically & keep deleted specs."""
    import yaml
    from fastapi.testclient import TestClient
    from forgecruise.config import (
        HostKind,
        RunnerKind,
        WorkspaceConfig,
        load_workspace_project_context,
        save_workspace_config,
    )

    ws = tmp_path / "iso-ws"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))

    for pid, branch in (("alpha", "develop"), ("beta", "main")):
        repo_dir = tmp_path / f"repo-{pid}"
        repo_dir.mkdir()
        p_dir = ws / "projects" / pid
        p_dir.mkdir(parents=True)
        (p_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": pid,
                    "repo_path": str(repo_dir),
                    "default_branch": branch,
                    "repo_url": f"https://bot:glpat-secret-{pid}@gitlab.example.com/org/{pid}.git",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    ctx_a = load_workspace_project_context(ws, "alpha")
    ctx_b = load_workspace_project_context(ws, "beta")
    store_spec_a = FilesystemSpecStore(ctx_a.specs_root, repo_root=ctx_a.control_root)
    store_spec_b = FilesystemSpecStore(ctx_b.specs_root, repo_root=ctx_b.control_root)
    store_spec_a.ensure_dirs()
    store_spec_b.ensure_dirs()

    spec_a = store_spec_a.create_spec(
        kind=SpecKind.FIX, slug="alpha-spec", target_branch="develop", owner="alice"
    )
    spec_b = store_spec_b.create_spec(
        kind=SpecKind.FIX, slug="beta-spec", target_branch="main", owner="bob"
    )
    deleted_spec = store_spec_b.create_spec(
        kind=SpecKind.FIX, slug="will-delete", target_branch="main", owner="bob"
    )

    # Corrupt project alpha's SQLite file with invalid bytes
    ctx_a.runtime_db.parent.mkdir(parents=True, exist_ok=True)
    ctx_a.runtime_db.write_bytes(b"THIS IS NOT A VALID SQLITE DATABASE FILE")

    # Populate project beta with run-999, run-1000 (same started_at) and a run for deleted_spec
    with RuntimeStore(ctx_b.runtime_db) as store_b:
        store_b.create_run(
            RunRecord(
                id="run-999",
                spec_id=spec_b.id,
                phase=RunPhase.MERGED,
                branch_name=f"fc/{spec_b.id}",
                target_branch="main",
                started_at="2026-12-23T10:00:00Z",
                updated_at="2026-12-23T10:01:00Z",
            )
        )
        store_b.create_run(
            RunRecord(
                id="run-1000",
                spec_id=spec_b.id,
                phase=RunPhase.MERGED,
                branch_name=f"fc/{spec_b.id}",
                target_branch="main",
                started_at="2026-12-23T10:00:00Z",
                updated_at="2026-12-23T10:02:00Z",
            )
        )
        store_b.create_run(
            RunRecord(
                id="run-1001",
                spec_id=deleted_spec.id,
                phase=RunPhase.ABORTED,
                branch_name=f"fc/{deleted_spec.id}",
                target_branch="main",
                started_at="2026-12-23T09:00:00Z",
                updated_at="2026-12-23T09:01:00Z",
            )
        )

    # Delete `deleted_spec`'s spec.md from disk
    del_path = store_spec_b.resolve_spec_path(deleted_spec)
    del_path.unlink()

    ws_app = create_workspace_app(ws, web_dist_dir=tmp_path / "no-dist")
    with TestClient(ws_app) as client:
        # Projects endpoint isolates alpha's DB error while keeping beta healthy & redacting URLs
        projs = {p["project_id"]: p for p in client.get("/api/projects").json()}
        assert projs["alpha"]["runtime_status"] == "error"
        assert projs["beta"]["runtime_status"] == "ok"
        assert "glpat-secret-" not in (projs["alpha"]["repo_url"] or "")
        assert "[REDACTED]" in (projs["alpha"]["repo_url"] or "")

        # Overview reports degraded (not 500) and still returns specs across both projects
        ov = client.get("/api/overview").json()
        assert ov["runtime_status"] == "degraded"
        assert ov["default_branch"] == "multi"

        # Specs expose per-spec `project_default_branch` instead of `"multi"`
        specs_by_key = {(s["project_id"], s["id"]): s for s in client.get("/api/specs").json()}
        assert specs_by_key[("alpha", spec_a.id)]["project_default_branch"] == "develop"
        assert specs_by_key[("beta", spec_b.id)]["project_default_branch"] == "main"

        # Runs sort deterministically (`run-1000` before `run-999`) and preserve deleted-spec run
        runs = client.get("/api/runs").json()
        assert [r["id"] for r in runs] == ["run-1000", "run-999", "run-1001"]

        # Filtering deleted-spec run by explicit `spec_id` preserves it when owner is omitted,
        # and does NOT misattribute it to an owner when `?owner=` is supplied
        assert [
            r["id"] for r in client.get("/api/runs", params={"spec_id": deleted_spec.id}).json()
        ] == ["run-1001"]
        assert (
            client.get("/api/runs", params={"spec_id": deleted_spec.id, "owner": "bob"}).json()
            == []
        )

        # Harness endpoint isolates alpha DB corruption cleanly without crashing beta
        assert client.get("/api/harness").status_code == 200


def test_sse_nonblocking_startup_barrier_and_single_repo_project_filter(tmp_path: Path) -> None:
    """SSE never blocks the event loop on startup/teardown and honors ?project= in single-repo."""
    import threading

    from forgecruise.config import ProjectConfig, save_config

    repo = tmp_path / "sse-single-project-repo"
    repo.mkdir()
    save_config(repo, ProjectConfig(project_name="single-svc", default_branch="main"))
    FilesystemSpecStore(repo / "specs", repo_root=repo).ensure_dirs()
    db_file = runtime_db_path(repo)
    with RuntimeStore(db_file) as writer:
        writer.append_event("run.step", "Single repo seed event", spec_id="FIX-001")

    # 1. While lifespan poller is blocked in its initial poll_once(), opening GET /api/events
    #    must NOT re-enter poll_once() or block the event loop for concurrent GET /api/health.
    entered = threading.Event()
    release = threading.Event()
    hook_calls = 0
    hook_lock = threading.Lock()

    def _first_cycle_barrier() -> None:
        nonlocal hook_calls
        with hook_lock:
            hook_calls += 1
            first = hook_calls == 1
        if first:
            entered.set()
            release.wait(timeout=5.0)

    app_startup = create_app(
        repo,
        web_dist_dir=tmp_path / "no-dist",
        poll_interval_sec=0.05,
    )
    app_startup.state.runtime.poll_hook = _first_cycle_barrier

    async def _verify_nonblocking_sse_startup() -> None:
        app_startup.state.runtime.start_poller(from_lifespan=True)
        try:
            assert entered.wait(timeout=2.0), "Background poller did not reach initial barrier"
            transport = httpx.ASGITransport(app=app_startup)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:

                async def _open_sse() -> str:
                    async with client.stream(
                        "GET",
                        "/api/events",
                        params={"project": "single-svc", "since_id": 0, "max_events": 1},
                    ) as resp:
                        assert resp.status_code == 200
                        return (await resp.aread()).decode("utf-8")

                sse_task = asyncio.create_task(_open_sse())
                # Give stream_events a moment to enter `await asyncio.to_thread(ensure_initialized)`
                await asyncio.sleep(0.05)

                # Event loop MUST stay responsive for /api/health while poller & SSE wait on barrier
                health = await asyncio.wait_for(client.get("/api/health"), timeout=1.0)
                assert health.status_code == 200
                # Poller hook must NOT have been re-entered by stream_events
                assert hook_calls == 1

                # Invalid project query still returns 404 in single-repo mode
                bad_proj = await asyncio.wait_for(
                    client.get("/api/events", params={"project": "wrong-project"}),
                    timeout=1.0,
                )
                assert bad_proj.status_code == 404

                # Releasing the barrier lets the single-repo ?project=single-svc SSE receive events
                release.set()
                sse_body = await asyncio.wait_for(sse_task, timeout=3.0)
                assert "event: run.step" in sse_body
                assert "Single repo seed event" in sse_body
        finally:
            release.set()
            app_startup.state.runtime.close()

    asyncio.run(_verify_nonblocking_sse_startup())


def test_harness_api_and_cli_diagnose_parity_with_skeptic_denominators_and_openapi(
    tmp_path: Path,
) -> None:
    """Verify GET /api/harness == `harness diagnose --json` and optional OpenAPI Skeptic fields."""
    import json

    from fastapi.testclient import TestClient
    from forgecruise.cli.main import app as cli_app
    from forgecruise.config import ProjectConfig, RunnerKind, save_config
    from typer.testing import CliRunner

    repo = tmp_path / "harness-parity-repo"
    repo.mkdir()
    save_config(
        repo,
        ProjectConfig(
            project_name="parity-demo",
            runner=RunnerKind.CODEX,
            coding_model="gpt-5.4",
            default_branch="main",
        ),
    )
    FilesystemSpecStore(repo / "specs", repo_root=repo).ensure_dirs()
    with RuntimeStore(runtime_db_path(repo)) as writer:
        writer.create_run(
            RunRecord(
                id="run-001",
                spec_id="FIX-001",
                phase=RunPhase.MERGED,
                branch_name="fc/FIX-001",
                target_branch="main",
                autofix_round=0,
                review_ms=100,
            )
        )
        writer.append_event(
            "review.skeptic_verified",
            "Verified 2 findings",
            spec_id="FIX-001",
            run_id="run-001",
            payload={"candidates": 2, "confirmed": 1, "refuted": 1, "verdicts_total": 2},
        )
        writer.append_event(
            "review.skeptic_skipped",
            "Skipped 3 findings",
            spec_id="FIX-001",
            run_id="run-001",
            payload={"skip_reason": "same_model", "candidates": 3},
        )

    api_app = create_app(repo, web_dist_dir=tmp_path / "no-dist")
    schema = api_app.openapi()
    tel_schema = schema["components"]["schemas"]["TelemetryReport"]
    required_tel = set(tel_schema.get("required", []))
    for field_name in (
        "skeptic_invoked_findings",
        "skeptic_confirmed",
        "skeptic_refuted",
        "skeptic_skipped_same_model",
        "skeptic_skipped_unknown_model",
    ):
        assert field_name in tel_schema["properties"]
        assert field_name not in required_tel

    with TestClient(api_app) as client:
        api_payload = client.get("/api/harness").json()

    cli_res = CliRunner().invoke(cli_app, ["harness", "diagnose", "--path", str(repo), "--json"])
    assert cli_res.exit_code == 0, cli_res.stdout
    cli_payload = json.loads(cli_res.stdout)

    assert api_payload == cli_payload
    assert api_payload["telemetry"]["skeptic_invoked_findings"] == 2
    assert api_payload["telemetry"]["skeptic_confirmed"] == 1
    assert api_payload["telemetry"]["skeptic_refuted"] == 1
    assert api_payload["telemetry"]["skeptic_skipped_same_model"] == 3
    assert api_payload["telemetry"]["false_positive_filter_rate"] == 0.5
    assert any("heterogeneous review_runner" in s["title"] for s in api_payload["suggestions"])
