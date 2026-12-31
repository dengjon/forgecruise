"""Integration tests for the read-only FastAPI `/api/*` surface, SSE stream, and SPA mount."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import httpx
import pytest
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
from forgecruise.store import ResearchAttemptRecord, RuntimeStore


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
        # Bounded O(1) batch queries: runs, specs_index, and spec_controls (zero N+1).
        assert len(executed_sql) <= 3, f"Expected O(1) SQL queries, saw {len(executed_sql)}"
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


def test_sse_poll_once_idle_fast_path_lower_tip_recovery_and_window_boundaries(
    tmp_path: Path,
) -> None:
    """Verify idle 0-scan fast path, same-inode lower-tip resets, store swaps, and window edge."""
    import sqlite3
    from unittest.mock import patch

    from forgecruise.api.app import _RESET_SENTINEL
    from forgecruise.config import ProjectConfig, save_config

    def _reset_events_in_place(db_path: Path) -> None:
        conn = sqlite3.connect(str(db_path))
        try:
            with conn:
                conn.execute("DELETE FROM events;")
                conn.execute("DELETE FROM sqlite_sequence WHERE name = 'events';")
        finally:
            conn.close()

    # 1. Empty startup sets _init_done; idle 0 -> 0 and N -> N polls skip list_specs & list_events
    repo = tmp_path / "sse-fast-path-repo"
    repo.mkdir()
    save_config(repo, ProjectConfig(project_name="fast-demo", default_branch="main"))
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    spec_store.create_spec(kind=SpecKind.FIX, slug="idle-check", owner="alice")

    db_file = runtime_db_path(repo)
    with RuntimeStore(db_file):
        pass  # Create schema with 0 events

    app = create_app(repo, web_dist_dir=tmp_path / "no-dist", max_buffer=3)
    rt = app.state.runtime
    orig_list_specs = FilesystemSpecStore.list_specs
    orig_list_events = RuntimeStore.list_events
    scan_calls = 0
    event_query_calls = 0

    def _count_list_specs(self: FilesystemSpecStore, *args: object, **kwargs: object) -> object:
        nonlocal scan_calls
        scan_calls += 1
        return orig_list_specs(self, *args, **kwargs)  # type: ignore[arg-type]

    def _count_list_events(self: RuntimeStore, *args: object, **kwargs: object) -> object:
        nonlocal event_query_calls
        event_query_calls += 1
        return orig_list_events(self, *args, **kwargs)  # type: ignore[arg-type]

    try:
        with (
            patch.object(FilesystemSpecStore, "list_specs", _count_list_specs),
            patch.object(RuntimeStore, "list_events", _count_list_events),
        ):
            assert rt._init_done.is_set() is False
            assert rt.poll_once() == []
            assert rt._initialized is True
            assert rt._init_done.is_set() is True
            assert scan_calls == 0
            assert event_query_calls == 0

            initial_epoch = rt.epoch
            assert rt.poll_once() == []
            assert rt.poll_once() == []
            assert rt.epoch == initial_epoch
            assert scan_calls == 0
            assert event_query_calls == 0

        # 2. Same-handle / same-inode lower-tip regression: 5 -> 0 -> 1 and 5 -> 2
        with RuntimeStore(db_file) as writer:
            for idx in range(1, 6):
                writer.append_event(
                    "run.step",
                    f"Initial {idx}",
                    spec_id="FIX-001",
                    payload={"owner": "alice"},
                )

        # Replay window is 3 so initial seed of 5 trims to [3, 4, 5], tip=5
        seeded = rt.poll_once()
        assert [ev.id for ev in seeded] == [3, 4, 5]
        proj_key = "fast-demo"
        inode_before = db_file.stat().st_ino
        store_before = rt._polled_stores[proj_key]()
        assert store_before is not None

        # Idle 5 -> 5 poll skips list_specs and list_events and preserves epoch
        epoch_after_seed = rt.epoch
        scan_calls = 0
        event_query_calls = 0
        with (
            patch.object(FilesystemSpecStore, "list_specs", _count_list_specs),
            patch.object(RuntimeStore, "list_events", _count_list_events),
        ):
            assert rt.poll_once() == []
            assert rt.epoch == epoch_after_seed
            assert scan_calls == 0
            assert event_query_calls == 0

        async def _verify_lower_tip_and_window() -> None:
            loop = asyncio.get_running_loop()
            transport = httpx.ASGITransport(app=app)
            with patch.object(rt, "start_poller"):
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as client:
                    # Register a live client before 5 -> 0 reset
                    tok1, sub1, *_ = rt.register_client(
                        loop=loop,
                        client_epoch=epoch_after_seed,
                        cursor_seq=5,
                        malformed_cursor=False,
                    )
                    try:
                        _reset_events_in_place(db_file)
                        assert db_file.stat().st_ino == inode_before

                        nonlocal event_query_calls
                        event_query_calls = 0
                        with patch.object(RuntimeStore, "list_events", _count_list_events):
                            emitted_zero = rt.poll_once()
                        assert emitted_zero == []
                        assert event_query_calls == 0
                        assert rt._polled_stores[proj_key]() is store_before
                        assert rt._last_raw_id[proj_key] == 0
                        epoch_after_zero = rt.epoch
                        assert epoch_after_zero != epoch_after_seed

                        # Live client receives reset sentinel
                        await asyncio.sleep(0)
                        assert sub1.queue.get_nowait() is _RESET_SENTINEL

                        # Stale-epoch reconnect gets epoch_mismatch reset
                        async with client.stream(
                            "GET",
                            "/api/events",
                            params={"since_id": 5, "max_events": 1},
                            headers={"Last-Event-ID": f"{epoch_after_seed}:5"},
                        ) as resp_stale:
                            stale_body = (await resp_stale.aread()).decode("utf-8")
                        assert "event: reset" in stale_body
                        assert '"reason":"epoch_mismatch"' in stale_body
                    finally:
                        rt.unregister_client(tok1)

                    # 0 -> 1: newly seeded raw ID=1 re-emits with monotonic SSE ID=6
                    with RuntimeStore(db_file) as writer:
                        ev1 = writer.append_event(
                            "run.step",
                            "Post-reset 1",
                            spec_id="FIX-001",
                            payload={"owner": "alice"},
                        )
                        assert ev1.id == 1
                    emitted_one = rt.poll_once()
                    assert [ev.id for ev in emitted_one] == [6]
                    assert emitted_one[0].message == "Post-reset 1"
                    assert rt._last_raw_id[proj_key] == 1

                    # Advance raw tip from 1 -> 5 (batch of 3 then 1 to stay inside max_buffer=3)
                    with RuntimeStore(db_file) as writer:
                        for idx in range(2, 5):
                            writer.append_event(
                                "run.step",
                                f"Fill {idx}",
                                spec_id="FIX-001",
                                payload={"owner": "alice"},
                            )
                    epoch_before_exact_window = rt.epoch
                    # Exact replay window boundary: tip - last_id == 3 == max_buffer -> NO reset!
                    tok_win, sub_win, *_ = rt.register_client(
                        loop=loop,
                        client_epoch=epoch_before_exact_window,
                        cursor_seq=6,
                        malformed_cursor=False,
                    )
                    try:
                        emitted_win = rt.poll_once()
                        assert [ev.id for ev in emitted_win] == [7, 8, 9]
                        assert rt.epoch == epoch_before_exact_window
                        await asyncio.sleep(0)
                        received_win = [sub_win.queue.get_nowait().event.id for _ in range(3)]
                        assert received_win == [7, 8, 9]
                    finally:
                        rt.unregister_client(tok_win)

                    with RuntimeStore(db_file) as writer:
                        writer.append_event(
                            "run.step", "Fill 5", spec_id="FIX-001", payload={"owner": "alice"}
                        )
                    assert [ev.id for ev in rt.poll_once()] == [10]
                    assert rt._last_raw_id[proj_key] == 5

                    # Overflow replay window boundary: tip - last_id == 4 == max_buffer + 1 -> RESET
                    epoch_before_overflow = rt.epoch
                    tok_ovf, sub_ovf, *_ = rt.register_client(
                        loop=loop,
                        client_epoch=epoch_before_overflow,
                        cursor_seq=10,
                        malformed_cursor=False,
                    )
                    try:
                        with RuntimeStore(db_file) as writer:
                            for idx in range(6, 10):
                                writer.append_event(
                                    "run.step",
                                    f"Overflow {idx}",
                                    spec_id="FIX-001",
                                    payload={"owner": "alice"},
                                )
                        emitted_ovf = rt.poll_once()
                        assert rt.epoch != epoch_before_overflow
                        assert [ev.message for ev in emitted_ovf] == [
                            "Overflow 7",
                            "Overflow 8",
                            "Overflow 9",
                        ]
                        assert [ev.id for ev in emitted_ovf] == [11, 12, 13]
                        await asyncio.sleep(0)
                        assert sub_ovf.queue.get_nowait() is _RESET_SENTINEL
                    finally:
                        rt.unregister_client(tok_ovf)

                    # Direct lower-tip regression: 9 -> 2 on same inode/handle
                    epoch_before_9_to_2 = rt.epoch
                    tok2, sub2, *_ = rt.register_client(
                        loop=loop,
                        client_epoch=epoch_before_9_to_2,
                        cursor_seq=13,
                        malformed_cursor=False,
                    )
                    try:
                        _reset_events_in_place(db_file)
                        assert db_file.stat().st_ino == inode_before
                        with RuntimeStore(db_file) as writer:
                            e_a = writer.append_event(
                                "run.step",
                                "Reborn 1",
                                spec_id="FIX-001",
                                payload={"owner": "alice"},
                            )
                            e_b = writer.append_event(
                                "run.step",
                                "Reborn 2",
                                spec_id="FIX-001",
                                payload={"owner": "alice"},
                            )
                            assert (e_a.id, e_b.id) == (1, 2)
                        emitted_reborn = rt.poll_once()
                        assert rt._polled_stores[proj_key]() is store_before
                        assert rt.epoch != epoch_before_9_to_2
                        assert [ev.id for ev in emitted_reborn] == [14, 15]
                        assert [ev.message for ev in emitted_reborn] == ["Reborn 1", "Reborn 2"]
                        await asyncio.sleep(0)
                        assert sub2.queue.get_nowait() is _RESET_SENTINEL

                        async with client.stream(
                            "GET",
                            "/api/events",
                            params={"since_id": 13, "max_events": 1},
                            headers={"Last-Event-ID": f"{epoch_before_9_to_2}:13"},
                        ) as resp_stale2:
                            stale_body2 = (await resp_stale2.aread()).decode("utf-8")
                        assert "event: reset" in stale_body2
                        assert '"reason":"epoch_mismatch"' in stale_body2
                    finally:
                        rt.unregister_client(tok2)

        asyncio.run(_verify_lower_tip_and_window())
    finally:
        rt.close()

    # 3. Workspace mode two-project lower-tip regression preserves globally monotonic SSE IDs
    ws = tmp_path / "ws-lower-tip"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))
    for pid in ("alpha", "beta"):
        r_dir = tmp_path / f"ws-repo-{pid}"
        r_dir.mkdir()
        p_dir = ws / "projects" / pid
        p_dir.mkdir(parents=True)
        (p_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {"project_name": pid, "repo_path": str(r_dir), "default_branch": "main"}
            ),
            encoding="utf-8",
        )
    ctx_a = load_workspace_project_context(ws, "alpha")
    ctx_b = load_workspace_project_context(ws, "beta")
    with RuntimeStore(ctx_a.runtime_db) as st_a, RuntimeStore(ctx_b.runtime_db) as st_b:
        for idx in range(1, 6):
            st_a.append_event("run.step", f"A{idx}", payload={"owner": "alice"})
        for idx in range(1, 3):
            st_b.append_event("run.step", f"B{idx}", payload={"owner": "bob"})

    ws_app = create_workspace_app(ws, web_dist_dir=tmp_path / "no-dist")
    rt_ws = ws_app.state.runtime
    try:
        seeded_ws = rt_ws.poll_once()
        assert [ev.id for ev in seeded_ws] == [1, 2, 3, 4, 5, 6, 7]
        epoch_ws_1 = rt_ws.epoch
        inode_a = ctx_a.runtime_db.stat().st_ino

        async def _verify_ws_lower_tip() -> None:
            loop = asyncio.get_running_loop()
            with patch.object(rt_ws, "start_poller"):
                tok, sub, *_ = rt_ws.register_client(
                    loop=loop, client_epoch=epoch_ws_1, cursor_seq=7, malformed_cursor=False
                )
                try:
                    _reset_events_in_place(ctx_a.runtime_db)
                    assert ctx_a.runtime_db.stat().st_ino == inode_a
                    with (
                        RuntimeStore(ctx_a.runtime_db) as st_a,
                        RuntimeStore(ctx_b.runtime_db) as st_b,
                    ):
                        st_a.append_event("run.step", "A-reborn-1", payload={"owner": "alice"})
                        st_a.append_event("run.step", "A-reborn-2", payload={"owner": "alice"})
                        st_b.append_event("run.step", "B-next-3", payload={"owner": "bob"})

                    emitted_ws = rt_ws.poll_once()
                    assert rt_ws.epoch != epoch_ws_1
                    assert [ev.id for ev in emitted_ws] == [8, 9, 10]
                    assert {ev.message for ev in emitted_ws} == {
                        "A-reborn-1",
                        "A-reborn-2",
                        "B-next-3",
                    }
                    await asyncio.sleep(0)
                    assert sub.queue.get_nowait() is _RESET_SENTINEL
                finally:
                    rt_ws.unregister_client(tok)

        asyncio.run(_verify_ws_lower_tip())
    finally:
        rt_ws.close()

    # 4. Store object swap at equal tip (5 -> 5) AND zero tip (0 -> 0) triggers reset
    swap_repo = tmp_path / "swap-repo"
    swap_repo.mkdir()
    save_config(swap_repo, ProjectConfig(project_name="swap-demo", default_branch="main"))
    FilesystemSpecStore(swap_repo / "specs", repo_root=swap_repo).ensure_dirs()

    db_eq_1 = tmp_path / "eq1.db"
    db_eq_2 = tmp_path / "eq2.db"
    for db_p, prefix in ((db_eq_1, "S1"), (db_eq_2, "S2")):
        with RuntimeStore(db_p) as w:
            for idx in range(1, 6):
                w.append_event("run.step", f"{prefix}-{idx}", payload={"owner": "alice"})

    ro_eq_1 = RuntimeStore(db_eq_1, read_only=True)
    ro_eq_2 = RuntimeStore(db_eq_2, read_only=True)
    app_eq = create_app(swap_repo, store=ro_eq_1, web_dist_dir=tmp_path / "no-dist")
    rt_eq = app_eq.state.runtime
    try:
        assert [ev.id for ev in rt_eq.poll_once()] == [1, 2, 3, 4, 5]
        epoch_eq_1 = rt_eq.epoch

        async def _verify_equal_tip_swap() -> None:
            loop = asyncio.get_running_loop()
            with patch.object(rt_eq, "start_poller"):
                tok, sub, *_ = rt_eq.register_client(
                    loop=loop, client_epoch=epoch_eq_1, cursor_seq=5, malformed_cursor=False
                )
                try:
                    rt_eq.store_pool._injected_ro["swap-demo"] = ro_eq_2
                    emitted_swapped = rt_eq.poll_once()
                    assert rt_eq.epoch != epoch_eq_1
                    assert [ev.id for ev in emitted_swapped] == [6, 7, 8, 9, 10]
                    assert [ev.message for ev in emitted_swapped] == [
                        "S2-1",
                        "S2-2",
                        "S2-3",
                        "S2-4",
                        "S2-5",
                    ]
                    await asyncio.sleep(0)
                    assert sub.queue.get_nowait() is _RESET_SENTINEL
                finally:
                    rt_eq.unregister_client(tok)

        asyncio.run(_verify_equal_tip_swap())
    finally:
        rt_eq.close()
        ro_eq_1.close()
        ro_eq_2.close()

    db_zero_1 = tmp_path / "z1.db"
    db_zero_2 = tmp_path / "z2.db"
    with RuntimeStore(db_zero_1), RuntimeStore(db_zero_2):
        pass
    ro_z1 = RuntimeStore(db_zero_1, read_only=True)
    ro_z2 = RuntimeStore(db_zero_2, read_only=True)
    app_z = create_app(swap_repo, store=ro_z1, web_dist_dir=tmp_path / "no-dist")
    rt_z = app_z.state.runtime
    try:
        assert rt_z.poll_once() == []
        epoch_z1 = rt_z.epoch

        async def _verify_zero_tip_swap() -> None:
            loop = asyncio.get_running_loop()
            with patch.object(rt_z, "start_poller"):
                tok, sub, *_ = rt_z.register_client(
                    loop=loop, client_epoch=epoch_z1, cursor_seq=0, malformed_cursor=False
                )
                try:
                    nonlocal event_query_calls
                    event_query_calls = 0
                    rt_z.store_pool._injected_ro["swap-demo"] = ro_z2
                    with patch.object(RuntimeStore, "list_events", _count_list_events):
                        assert rt_z.poll_once() == []
                    assert event_query_calls == 0
                    assert rt_z.epoch != epoch_z1
                    await asyncio.sleep(0)
                    assert sub.queue.get_nowait() is _RESET_SENTINEL
                finally:
                    rt_z.unregister_client(tok)

        asyncio.run(_verify_zero_tip_swap())
    finally:
        rt_z.close()
        ro_z1.close()
        ro_z2.close()


def test_sse_lazy_spec_owner_resolution_counts_attribution_and_handoff(tmp_path: Path) -> None:
    """Verify lazy single-tick spec_owners scanning, exact ?owner= rules, and handoff sharing."""
    from unittest.mock import patch

    from forgecruise.config import ProjectConfig, save_config
    from forgecruise.projections import HandoffSnapshotResult

    repo = tmp_path / "lazy-owner-repo"
    repo.mkdir()
    save_config(repo, ProjectConfig(project_name="owner-demo", default_branch="main"))
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    spec_alice = spec_store.create_spec(
        kind=SpecKind.FIX, slug="owned-by-alice", owner="alice", allowed_paths=["app/"]
    )
    db_file = runtime_db_path(repo)
    with RuntimeStore(db_file):
        pass

    orig_list_specs = FilesystemSpecStore.list_specs
    scan_calls = 0

    def _count_list_specs(self: FilesystemSpecStore, *args: object, **kwargs: object) -> object:
        nonlocal scan_calls
        scan_calls += 1
        return orig_list_specs(self, *args, **kwargs)  # type: ignore[arg-type]

    app = create_app(repo, web_dist_dir=tmp_path / "no-dist")
    rt = app.state.runtime
    try:
        rt.poll_once()

        with patch.object(FilesystemSpecStore, "list_specs", _count_list_specs):
            # 1. Explicit string owner (including empty string "") -> 0 list_specs calls
            with RuntimeStore(db_file) as w:
                w.append_event(
                    "run.step",
                    "Owned alice",
                    spec_id=spec_alice.id,
                    payload={"owner": "alice"},
                )
                w.append_event(
                    "run.step",
                    "Explicit empty owner",
                    spec_id=spec_alice.id,
                    payload={"owner": ""},
                )
            scan_calls = 0
            emitted_str = rt.poll_once()
            assert scan_calls == 0
            assert len(emitted_str) == 2

            async def _read_sse_events(params: dict[str, object]) -> str:
                transport = httpx.ASGITransport(app=app)
                async with (
                    httpx.AsyncClient(transport=transport, base_url="http://testserver") as client,
                    client.stream("GET", "/api/events", params=params) as resp,
                ):
                    assert resp.status_code == 200
                    return (await resp.aread()).decode("utf-8")

            # `?owner=alice` matches "Owned alice", NOT "Explicit empty owner"
            alice_stream = asyncio.run(
                _read_sse_events({"since_id": 0, "owner": "alice", "max_events": 1})
            )
            assert "Owned alice" in alice_stream
            assert "Explicit empty owner" not in alice_stream

            # Verify buffered owner attribution directly for negative filter parity
            buffered_by_msg = {b.event.message: b for b in rt._events}
            assert buffered_by_msg["Owned alice"].owner == "alice"
            assert buffered_by_msg["Explicit empty owner"].owner == ""

            # 2. Missing spec_id with missing owner -> 0 list_specs calls
            with RuntimeStore(db_file) as w:
                w.append_event("daemon.heartbeat", "No spec id", spec_id=None, payload={})
            scan_calls = 0
            rt.poll_once()
            assert scan_calls == 0
            assert rt._events[-1].owner is None

            # 3. Multiple missing/non-string owner events in one batch -> exactly 1 list_specs call
            with RuntimeStore(db_file) as w:
                w.append_event("run.step", "Missing owner 1", spec_id=spec_alice.id, payload={})
                w.append_event(
                    "run.step", "Non-string owner 2", spec_id=spec_alice.id, payload={"owner": 123}
                )
                w.append_event(
                    "run.step", "Null owner 3", spec_id=spec_alice.id, payload={"owner": None}
                )
            scan_calls = 0
            emitted_batch = rt.poll_once()
            assert scan_calls == 1
            assert len(emitted_batch) == 3
            for msg in ("Missing owner 1", "Non-string owner 2", "Null owner 3"):
                assert next(b.owner for b in rt._events if b.event.message == msg) == "alice"

            # 4. Shared scan across WAL + handoff in same tick
            env_unowned = HandoffEnvelope(
                project_id="owner-demo",
                spec_id=spec_alice.id,
                spec_sha=compute_spec_sha(spec_alice),
                owner=None,
                executor_host="host-a",
                stage=HandoffStage.DISPATCH,
                state=HandoffState.READY_FOR_CONVERGE,
                reason="Unowned handoff 1",
            )
            env_owned = env_unowned.model_copy(
                update={"owner": "alice", "reason": "Owned handoff 2"}
            )

            # 4a. Unowned WAL + unowned handoff -> 1 total scan
            with RuntimeStore(db_file) as w:
                w.append_event("run.step", "WAL unowned + handoff", spec_id=spec_alice.id)
            scan_calls = 0
            with patch(
                "forgecruise.api.app.load_handoff_envelopes_readonly",
                return_value=HandoffSnapshotResult(
                    envelopes={spec_alice.id: env_unowned},
                    snapshot_at=env_unowned.updated_at,
                    freshness="local_ref",
                ),
            ):
                emitted_shared = rt.poll_once()
            assert scan_calls == 1
            assert len(emitted_shared) == 2
            assert rt._events[-1].event.event_type == "handoff.updated"
            assert rt._events[-1].owner == "alice"

            # 4b. Owned WAL + ownerless handoff -> 1 total scan
            with RuntimeStore(db_file) as w:
                w.append_event(
                    "run.step",
                    "WAL owned + unowned handoff",
                    spec_id=spec_alice.id,
                    payload={"owner": "alice"},
                )
            scan_calls = 0
            with patch(
                "forgecruise.api.app.load_handoff_envelopes_readonly",
                return_value=HandoffSnapshotResult(
                    envelopes={spec_alice.id: env_unowned},
                    snapshot_at=env_unowned.updated_at,
                    freshness="local_ref",
                ),
            ):
                rt.poll_once()
            assert scan_calls == 1

            # 4c. Owned WAL + owned handoff -> 0 scans
            with RuntimeStore(db_file) as w:
                w.append_event(
                    "run.step",
                    "WAL owned + owned handoff",
                    spec_id=spec_alice.id,
                    payload={"owner": "alice"},
                )
            scan_calls = 0
            with patch(
                "forgecruise.api.app.load_handoff_envelopes_readonly",
                return_value=HandoffSnapshotResult(
                    envelopes={spec_alice.id: env_owned},
                    snapshot_at=env_owned.updated_at,
                    freshness="local_ref",
                ),
            ):
                emitted_both_owned = rt.poll_once()
            assert scan_calls == 0
            assert len(emitted_both_owned) == 2

            # 5. unavailable -> empty handoff transition retains cached owner with 0 scans
            scan_calls = 0
            with patch(
                "forgecruise.api.app.load_handoff_envelopes_readonly",
                return_value=HandoffSnapshotResult(
                    envelopes={}, snapshot_at=None, freshness="unavailable"
                ),
            ):
                assert rt.poll_once() == []
            assert scan_calls == 0

            with patch(
                "forgecruise.api.app.load_handoff_envelopes_readonly",
                return_value=HandoffSnapshotResult(
                    envelopes={}, snapshot_at=None, freshness="empty"
                ),
            ):
                vanished_evs = rt.poll_once()
            assert scan_calls == 0
            assert len(vanished_evs) == 1
            assert vanished_evs[0].event_type == "handoff.updated"
            assert vanished_evs[0].payload.get("cleared") is True
            assert vanished_evs[0].payload.get("owner") == "alice"
            assert rt._events[-1].owner == "alice"

            # 6. Edited & deleted spec.md owners reflect accurately across consecutive ticks
            spec_store.save_spec(spec_alice.model_copy(update={"owner": "bob"}))
            with RuntimeStore(db_file) as w:
                w.append_event("run.step", "After owner edit", spec_id=spec_alice.id)
            scan_calls = 0
            rt.poll_once()
            assert scan_calls == 1
            assert rt._events[-1].owner == "bob"

            spec_store.resolve_spec_path(spec_alice).unlink()
            with RuntimeStore(db_file) as w:
                w.append_event("run.step", "After spec delete", spec_id=spec_alice.id)
            scan_calls = 0
            rt.poll_once()
            assert scan_calls == 1
            assert rt._events[-1].owner is None

            # 7. Empty specs/ and corrupt spec.md sentinel: at most 1 attempted scan per tick
            with RuntimeStore(db_file) as w:
                w.append_event("run.step", "Empty specs 1", spec_id="FIX-001")
                w.append_event("run.step", "Empty specs 2", spec_id="FIX-002")
                w.append_event("run.step", "Empty specs 3", spec_id="FIX-003")
            scan_calls = 0
            rt.poll_once()
            assert scan_calls == 1

            corrupt_dir = spec_store.active_dir / "FIX-999-corrupt"
            corrupt_dir.mkdir(parents=True)
            (corrupt_dir / "spec.md").write_text("---\nid: [broken\n---\n", encoding="utf-8")
            with RuntimeStore(db_file) as w:
                w.append_event("run.step", "Corrupt specs 1", spec_id="FIX-001")
                w.append_event("run.step", "Corrupt specs 2", spec_id="FIX-002")
            scan_calls = 0
            rt.poll_once()
            assert scan_calls == 1
            assert rt._events[-1].owner is None
    finally:
        rt.close()

    # 8. Duplicate spec IDs across two workspace projects resolve per-project without bleed
    ws = tmp_path / "dup-spec-id-ws"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))
    for pid, owner_name in (("alpha", "alice"), ("beta", "bob")):
        r_dir = tmp_path / f"dup-repo-{pid}"
        r_dir.mkdir()
        p_dir = ws / "projects" / pid
        p_dir.mkdir(parents=True)
        (p_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {"project_name": pid, "repo_path": str(r_dir), "default_branch": "main"}
            ),
            encoding="utf-8",
        )
        ctx = load_workspace_project_context(ws, pid)
        s_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
        s_store.ensure_dirs()
        created = s_store.create_spec(
            kind=SpecKind.FIX, slug=f"{pid}-shared-id", spec_id="FIX-001", owner=owner_name
        )
        assert created.id == "FIX-001"
        with RuntimeStore(ctx.runtime_db) as st:
            st.append_event("run.step", f"Event from {pid}", spec_id="FIX-001")

    ws_app = create_workspace_app(ws, web_dist_dir=tmp_path / "no-dist")
    rt_ws = ws_app.state.runtime
    try:
        scan_calls = 0
        with patch.object(FilesystemSpecStore, "list_specs", _count_list_specs):
            rt_ws.poll_once()
        assert scan_calls == 2

        async def _verify_workspace_owner_isolation() -> None:
            transport = httpx.ASGITransport(app=ws_app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                async with client.stream(
                    "GET", "/api/events", params={"since_id": 0, "owner": "alice", "max_events": 1}
                ) as resp_a:
                    body_a = (await resp_a.aread()).decode("utf-8")
                async with client.stream(
                    "GET", "/api/events", params={"since_id": 0, "owner": "bob", "max_events": 1}
                ) as resp_b:
                    body_b = (await resp_b.aread()).decode("utf-8")
            assert "Event from alpha" in body_a
            assert "Event from beta" not in body_a
            assert "Event from beta" in body_b
            assert "Event from alpha" not in body_b

        asyncio.run(_verify_workspace_owner_isolation())
    finally:
        rt_ws.close()


def test_sse_default_poll_interval_watermark_wait_cap_and_factory_overrides(
    tmp_path: Path,
) -> None:
    """Verify 0.5s steady cadence, 0.15s capped watermark wait, and factory overrides/clamping."""
    import threading
    from unittest.mock import patch

    from forgecruise.api.app import DEFAULT_SSE_INIT_WAIT_SEC, DEFAULT_SSE_POLL_INTERVAL_SEC
    from forgecruise.config import ProjectConfig, save_config

    assert DEFAULT_SSE_POLL_INTERVAL_SEC == 0.5
    assert DEFAULT_SSE_INIT_WAIT_SEC == 0.15

    repo = tmp_path / "cadence-repo"
    repo.mkdir()
    save_config(repo, ProjectConfig(project_name="cadence-demo", default_branch="main"))
    FilesystemSpecStore(repo / "specs", repo_root=repo).ensure_dirs()

    # 1. Blocked default-interval poller caps watermark() wait at DEFAULT_SSE_INIT_WAIT_SEC (0.15s)
    entered_default = threading.Event()
    release_default = threading.Event()

    def _block_default() -> None:
        entered_default.set()
        release_default.wait(timeout=5.0)

    app_default = create_app(repo, web_dist_dir=tmp_path / "no-dist")
    rt_default = app_default.state.runtime
    assert rt_default.poll_interval_sec == 0.5
    rt_default.poll_hook = _block_default
    try:
        rt_default.start_poller(from_lifespan=True)
        assert entered_default.wait(timeout=2.0)
        captured_timeouts: list[float | None] = []

        def _spy_wait(timeout: float | None = None) -> bool:
            captured_timeouts.append(timeout)
            return False

        with patch.object(rt_default._init_done, "wait", side_effect=_spy_wait):
            wm_id, wm_epoch = rt_default.watermark()
        assert wm_id == 0
        assert wm_epoch == rt_default.epoch
        assert captured_timeouts == [DEFAULT_SSE_INIT_WAIT_SEC]
    finally:
        release_default.set()
        rt_default.close()

    # 2. Smaller explicit poll_interval_sec (0.05s) is honored by watermark()
    entered_fast = threading.Event()
    release_fast = threading.Event()

    def _block_fast() -> None:
        entered_fast.set()
        release_fast.wait(timeout=5.0)

    app_fast = create_app(repo, web_dist_dir=tmp_path / "no-dist", poll_interval_sec=0.05)
    rt_fast = app_fast.state.runtime
    assert rt_fast.poll_interval_sec == 0.05
    rt_fast.poll_hook = _block_fast
    try:
        rt_fast.start_poller(from_lifespan=True)
        assert entered_fast.wait(timeout=2.0)
        fast_timeouts: list[float | None] = []

        def _spy_fast_wait(timeout: float | None = None) -> bool:
            fast_timeouts.append(timeout)
            return False

        with patch.object(rt_fast._init_done, "wait", side_effect=_spy_fast_wait):
            rt_fast.watermark()
        assert fast_timeouts == [0.05]
    finally:
        release_fast.set()
        rt_fast.close()

    # 3. create_app & create_workspace_app pass poll_interval_sec overrides & clamp tiny values
    app_custom = create_app(repo, web_dist_dir=tmp_path / "no-dist", poll_interval_sec=0.25)
    app_clamped = create_app(repo, web_dist_dir=tmp_path / "no-dist", poll_interval_sec=0.001)
    try:
        assert app_custom.state.runtime.poll_interval_sec == 0.25
        assert app_clamped.state.runtime.poll_interval_sec == 0.01
    finally:
        app_custom.state.runtime.close()
        app_clamped.state.runtime.close()

    ws = tmp_path / "cadence-ws"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))
    ws_default = create_workspace_app(ws, web_dist_dir=tmp_path / "no-dist")
    ws_custom = create_workspace_app(ws, web_dist_dir=tmp_path / "no-dist", poll_interval_sec=0.25)
    ws_clamped = create_workspace_app(
        ws, web_dist_dir=tmp_path / "no-dist", poll_interval_sec=0.001
    )
    try:
        assert ws_default.state.runtime.poll_interval_sec == 0.5
        assert ws_custom.state.runtime.poll_interval_sec == 0.25
        assert ws_clamped.state.runtime.poll_interval_sec == 0.01
    finally:
        ws_default.state.runtime.close()
        ws_custom.state.runtime.close()
        ws_clamped.state.runtime.close()


def test_harness_incident_oracle_trial_merge(tmp_path: Path) -> None:
    """End-to-end local incident oracle for FEAT-034.

    Proves:
    - Failed attempt R1 + later merged retry R2 preserves R1 incident
      (`affected_deliveries == 1`, `merged_deliveries == 1`, `latest_evidence[0].run_id == R1`).
    - Dual local+remote verification failure is counted ONCE carrying both facets.
    - Non-mixing accounting across `gate:*`, `review:*`, and `step:*` clusters.
    - Mixed legacy (`outcome_code=None`, `duration_measured=False`) + current records.
    - Bounded chunked SQL query count with zero full-table loads when owner-scoped,
      fetching `output_excerpt` ONLY for selected `latest_evidence` step IDs.
    - Read-side redaction of `latest_evidence.excerpt` and `mode=ro` zero DDL/DML.
    - Byte-for-byte parity between `GET /api/harness` and `forgecruise harness diagnose --json`,
      plus `harness report` JSON backward compatibility & latency sample counts in text.
    - Zero Independent Reviewer exposure (Epistemic Reviewer Isolation).
    """
    import json
    import sqlite3

    from fastapi.testclient import TestClient
    from forgecruise.cli.main import app as cli_app
    from forgecruise.config import ProjectConfig, RunnerKind, save_config
    from forgecruise.models import (
        CheckStatus,
        FindingDisposition,
        FindingSeverity,
        ReviewFinding,
        ReviewRequest,
        SpecStatus,
        StepKind,
        StepOutcomeCode,
        StepStatus,
        TimelineStep,
    )
    from typer.testing import CliRunner

    repo = tmp_path / "incident-oracle-repo"
    repo.mkdir()
    save_config(
        repo,
        ProjectConfig(
            project_name="oracle-demo",
            runner=RunnerKind.MOCK,
            default_branch="main",
        ),
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    spec_a1 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="trial-merge-retry",
        title="Feature merged on retry R2 after R1 failure",
        target_branch="main",
        owner="alice",
        allowed_paths=["app/"],
    )
    spec_a1 = spec_store.save_spec(spec_a1.model_copy(update={"status": SpecStatus.MERGED}))
    spec_a2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="legacy-unknown-step",
        title="Legacy unmeasured step failure",
        target_branch="main",
        owner="alice",
        allowed_paths=["app/"],
    )
    spec_bob = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="bob-noise",
        title="Other owner noise runs",
        target_branch="main",
        owner="bob",
        allowed_paths=["app/"],
    )

    secret_verify = "ghp_VerifySecretToken9876543210"
    secret_prsync = "Bearer prsync_secret_bearer_token_42"

    with RuntimeStore(runtime_db_path(repo)) as writer:
        # 1. R1 (failed attempt on FEAT-001) with circuit breaker + dual verify + pr_sync + finding
        writer.create_run(
            RunRecord(
                id="run-001",
                spec_id=spec_a1.id,
                phase=RunPhase.NEEDS_HUMAN,
                branch_name=f"fc/{spec_a1.id}",
                target_branch="main",
                autofix_round=2,
                needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                status_reason="Verification failed after 2 autofix rounds.",
                coding_ms=500,
                review_ms=300,
                autofix_ms=200,
                verify_ms=1450,
                started_at="2026-12-26T09:00:00Z",
                updated_at="2026-12-26T09:05:00Z",
                finished_at="2026-12-26T09:05:00Z",
            )
        )
        writer.add_step(
            TimelineStep(
                id="step-r1-prsync",
                run_id="run-001",
                round_num=0,
                kind=StepKind.PR_SYNC,
                status=StepStatus.FAILED,
                summary="Failed to push branch to remote",
                duration_ms=320,
                output_excerpt=f"remote auth error: {secret_prsync}",
                started_at="2026-12-26T09:01:00Z",
                finished_at="2026-12-26T09:01:01Z",
                outcome_code=StepOutcomeCode.PR_SYNC_ERROR.value,
                duration_measured=True,
            )
        )
        writer.add_step(
            TimelineStep(
                id="step-r1-verify",
                run_id="run-001",
                round_num=2,
                kind=StepKind.VERIFY,
                status=StepStatus.FAILED,
                summary="pytest and remote CI checks failed",
                duration_ms=1450,
                output_excerpt=f"FAILED test_core.py token={secret_verify}",
                started_at="2026-12-26T09:04:00Z",
                finished_at="2026-12-26T09:05:00Z",
                outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
                local_exit_code=2,
                remote_checks_status=CheckStatus.FAILED,
                duration_measured=True,
            )
        )
        writer.add_findings(
            [
                ReviewFinding(
                    id="f-r1-1",
                    run_id="run-001",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="correctness",
                    title="Missing null check",
                    detail="Handle None input before dereferencing.",
                    disposition=FindingDisposition.ACTIVE,
                )
            ]
        )

        # 2. R2 (later retry of FEAT-001 that cleanly merged!)
        writer.create_run(
            RunRecord(
                id="run-002",
                spec_id=spec_a1.id,
                phase=RunPhase.MERGED,
                branch_name=f"fc/{spec_a1.id}",
                target_branch="main",
                autofix_round=0,
                coding_ms=420,
                review_ms=260,
                verify_ms=900,
                started_at="2026-12-26T10:00:00Z",
                updated_at="2026-12-26T10:03:00Z",
                finished_at="2026-12-26T10:03:00Z",
            )
        )
        writer.add_step(
            TimelineStep(
                id="step-r2-verify-ok",
                run_id="run-002",
                round_num=0,
                kind=StepKind.VERIFY,
                status=StepStatus.PASSED,
                summary="pytest passed",
                duration_ms=900,
                output_excerpt="10 passed",
                started_at="2026-12-26T10:02:00Z",
                finished_at="2026-12-26T10:03:00Z",
                outcome_code=StepOutcomeCode.PASSED.value,
                local_exit_code=0,
                remote_checks_status=CheckStatus.PASSED,
                duration_measured=True,
            )
        )

        # 3. Legacy row on alice's FEAT-002 (`outcome_code=None`, `duration_measured=False`)
        writer.create_run(
            RunRecord(
                id="run-003",
                spec_id=spec_a2.id,
                phase=RunPhase.ABORTED,
                branch_name=f"fc/{spec_a2.id}",
                target_branch="main",
                started_at="2026-12-26T11:00:00Z",
                updated_at="2026-12-26T11:01:00Z",
                finished_at="2026-12-26T11:01:00Z",
            )
        )
        writer.add_step(
            TimelineStep(
                id="step-r3-legacy",
                run_id="run-003",
                round_num=0,
                kind=StepKind.CODING,
                status=StepStatus.FAILED,
                summary="timeout pushing PR in legacy schema",
                duration_ms=999,
                output_excerpt="legacy raw stderr",
                started_at="2026-12-26T11:00:10Z",
                finished_at="2026-12-26T11:01:00Z",
                outcome_code=None,
                duration_measured=False,
            )
        )

        # 4. Bob's 25 background runs (must NOT be loaded when filtering owner=alice!)
        for idx in range(4, 29):
            rid = f"run-{idx:03d}"
            writer.create_run(
                RunRecord(
                    id=rid,
                    spec_id=spec_bob.id,
                    phase=RunPhase.ABORTED,
                    branch_name=f"fc/{spec_bob.id}",
                    target_branch="main",
                    started_at=f"2026-12-26T12:{idx:02d}:00Z",
                    updated_at=f"2026-12-26T12:{idx:02d}:30Z",
                )
            )
            writer.add_step(
                TimelineStep(
                    id=f"step-bob-{idx}",
                    run_id=rid,
                    round_num=0,
                    kind=StepKind.CODING,
                    status=StepStatus.FAILED,
                    summary="Bob coding timeout",
                    duration_ms=5000,
                    output_excerpt="bob huge stderr " + ("Z" * 1000),
                    outcome_code=StepOutcomeCode.CODING_TIMEOUT.value,
                    duration_measured=True,
                )
            )
            writer.add_findings(
                [
                    ReviewFinding(
                        id=f"f-bob-{idx}",
                        run_id=rid,
                        round_num=0,
                        severity=FindingSeverity.MAJOR,
                        category="bob_only",
                        title="Bob finding",
                        detail="Bob detail",
                        disposition=FindingDisposition.ACTIVE,
                    )
                ]
            )

    # Strict mode=ro SQLite authorizer + SQL trace asserting bounded queries & zero writes
    ro_store = RuntimeStore(runtime_db_path(repo), read_only=True)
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

    ro_store._conn.set_authorizer(_ro_authorizer)  # noqa: SLF001
    try:
        api_app = create_app(
            repo,
            store=ro_store,
            web_dist_dir=tmp_path / "no-dist",
            poll_interval_sec=60.0,
        )
        with TestClient(api_app) as client:
            api_app.state.runtime.ensure_initialized()
            # Trace strictly the owner=alice /api/harness request
            ro_store._conn.set_trace_callback(traced_sql.append)  # noqa: SLF001
            resp_alice = client.get("/api/harness", params={"owner": "alice"})
            ro_store._conn.set_trace_callback(None)  # noqa: SLF001
            assert resp_alice.status_code == 200
            alice_api = resp_alice.json()

            resp_all = client.get("/api/harness")
            assert resp_all.status_code == 200
            all_api = resp_all.json()

        assert write_attempts == [], f"Unexpected DDL/DML in mode=ro: {write_attempts}"

        # Assert bounded SQL query count & zero full-table loads when owner-scoped
        data_selects = [
            sql
            for sql in traced_sql
            if sql.lstrip().upper().startswith("SELECT ") and "LIMIT 0" not in sql.upper()
        ]
        # Bounded: runs(1) + findings(1) + failed_steps(1) + events(1) + targeted_excerpts(1) = 5
        assert len(data_selects) <= 5, f"Expected <=5 bounded queries, got: {data_selects}"
        runs_selects = [s for s in data_selects if "FROM RUNS" in s.upper()]
        assert len(runs_selects) == 1 and "SPEC_ID IN (" in runs_selects[0].upper()
        step_selects = [s for s in data_selects if "FROM TIMELINE_STEPS" in s.upper()]
        assert len(step_selects) == 2  # 1 projected steps query + 1 targeted excerpt lookup
        projected_step_sql = [s for s in step_selects if "RUN_ID IN (" in s.upper()][0]
        assert "output_excerpt" not in projected_step_sql.lower()
        assert "diff_excerpt" not in projected_step_sql.lower()
        excerpt_sql = [s for s in step_selects if "WHERE ID IN (" in s.upper()][0]
        assert "output_excerpt" in excerpt_sql.lower()
        assert "step-bob-" not in excerpt_sql

        # Verify alice scope excludes bob completely
        assert alice_api["telemetry"]["total_runs"] == 3
        alice_clusters = {c["cluster_key"]: c for c in alice_api["clusters"]}
        assert "review:bob_only" not in alice_clusters
        assert "step:coding:coding_timeout" not in alice_clusters

        # Non-mixing: gate, finding, and step clusters coexist separately with exact counts
        assert alice_clusters["gate:circuit_breaker:verify"]["occurrence_count"] == 1
        assert alice_clusters["gate:circuit_breaker:verify"]["affected_deliveries"] == 1
        assert alice_clusters["gate:circuit_breaker:verify"]["merged_deliveries"] == 1
        assert alice_clusters["gate:circuit_breaker:verify"]["latest_evidence"][0]["run_id"] == (
            "run-001"
        )
        assert alice_clusters["review:correctness"]["occurrence_count"] == 1
        assert alice_clusters["review:correctness"]["affected_deliveries"] == 1
        assert alice_clusters["review:correctness"]["merged_deliveries"] == 1
        assert alice_clusters["review:correctness"]["latest_evidence"][0]["run_id"] == "run-001"

        # Failed-attempt retention after R2 merge + dual local+remote verify counted ONCE
        verify_c = alice_clusters["step:verify:verify_failed"]
        assert verify_c["count"] == 1
        assert verify_c["occurrence_count"] == 1
        assert verify_c["affected_attempts"] == 1
        assert verify_c["affected_deliveries"] == 1
        assert verify_c["merged_deliveries"] == 1
        assert verify_c["measured_ms"] == 1450
        assert verify_c["measured_count"] == 1
        assert len(verify_c["latest_evidence"]) == 1
        v_ev = verify_c["latest_evidence"][0]
        assert v_ev["run_id"] == "run-001"  # Points directly to failing attempt R1, NOT merged R2!
        assert v_ev["step_id"] == "step-r1-verify"
        assert v_ev["duration_ms"] == 1450
        assert v_ev["duration_measured"] is True
        assert "local_exit_code=2" in v_ev["summary"]
        assert "remote_checks=failed" in v_ev["summary"]
        assert secret_verify not in v_ev["excerpt"]
        assert "[REDACTED]" in v_ev["excerpt"]

        # Known pr_sync_error cluster & read-side redaction
        prsync_c = alice_clusters["step:pr_sync:pr_sync_error"]
        assert prsync_c["affected_deliveries"] == 1
        assert prsync_c["merged_deliveries"] == 1
        assert prsync_c["latest_evidence"][0]["run_id"] == "run-001"
        assert secret_prsync not in prsync_c["latest_evidence"][0]["excerpt"]
        assert "[REDACTED]" in prsync_c["latest_evidence"][0]["excerpt"]

        # Legacy unknown + unmeasured honesty (zero regex inference!)
        legacy_c = alice_clusters["step:coding:unknown"]
        assert legacy_c["occurrence_count"] == 1
        assert legacy_c["affected_deliveries"] == 1
        assert legacy_c["merged_deliveries"] == 0
        assert legacy_c["measured_count"] == 0
        assert legacy_c["measured_ms"] == 0
        l_ev = legacy_c["latest_evidence"][0]
        assert l_ev["run_id"] == "run-003"
        assert l_ev["outcome_code"] is None
        assert l_ev["duration_measured"] is False
        assert l_ev["duration_ms"] is None

        # Secrets never appear anywhere in API response text
        alice_serialized = json.dumps(alice_api)
        assert secret_verify not in alice_serialized
        assert secret_prsync not in alice_serialized

        # CLI-vs-API parity for both unfiltered and --owner alice scopes
        cli_runner = CliRunner()
        cli_alice_res = cli_runner.invoke(
            cli_app, ["harness", "diagnose", "--path", str(repo), "--owner", "alice", "--json"]
        )
        assert cli_alice_res.exit_code == 0, cli_alice_res.stdout
        assert json.loads(cli_alice_res.stdout) == alice_api

        cli_all_res = cli_runner.invoke(
            cli_app, ["harness", "diagnose", "--path", str(repo), "--json"]
        )
        assert cli_all_res.exit_code == 0, cli_all_res.stdout
        assert json.loads(cli_all_res.stdout) == all_api

        # `harness report --json` preserves TelemetryReport backward compatibility,
        # and human-readable text displays latencies alongside exact sample counts
        rep_json_res = cli_runner.invoke(
            cli_app, ["harness", "report", "--path", str(repo), "--owner", "alice", "--json"]
        )
        assert rep_json_res.exit_code == 0, rep_json_res.stdout
        assert json.loads(rep_json_res.stdout) == alice_api["telemetry"]

        rep_text_res = cli_runner.invoke(
            cli_app, ["harness", "report", "--path", str(repo), "--owner", "alice"]
        )
        assert rep_text_res.exit_code == 0, rep_text_res.stdout
        assert "coding" in rep_text_res.stdout and "(n=2)" in rep_text_res.stdout
        assert "autofix" in rep_text_res.stdout and "(n=1)" in rep_text_res.stdout
        assert "verify" in rep_text_res.stdout

        diag_text_res = cli_runner.invoke(
            cli_app, ["harness", "diagnose", "--path", str(repo), "--owner", "alice"]
        )
        assert diag_text_res.exit_code == 0, diag_text_res.stdout
        assert "step:verify:verify_failed" in diag_text_res.stdout
        assert "run-001" in diag_text_res.stdout
        assert secret_verify not in diag_text_res.stdout

        # Zero Independent Reviewer exposure: ReviewRequest exposes no clusters/suggestions/lessons
        forbidden_review_fields = {
            "clusters",
            "failure_clusters",
            "latest_evidence",
            "suggestions",
            "lessons",
            "harness_snapshot",
        }
        assert forbidden_review_fields.isdisjoint(set(ReviewRequest.model_fields.keys()))
    finally:
        ro_store.close()


def test_harness_multi_project_merge_preserves_additive_cluster_fields(tmp_path: Path) -> None:
    """Multi-project GET /api/harness merges additive FailureCluster fields & redacts excerpts."""
    import json

    import yaml
    from fastapi.testclient import TestClient
    from forgecruise.cli.main import app as cli_app
    from forgecruise.config import (
        HostKind,
        RunnerKind,
        WorkspaceConfig,
        load_workspace_project_context,
        save_workspace_config,
    )
    from forgecruise.models import SpecStatus, StepKind, StepOutcomeCode, StepStatus, TimelineStep
    from typer.testing import CliRunner

    ws = tmp_path / "multi-harness-ws"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))

    for pid, merged_retry, ts, dur_ms, token in (
        ("alpha", True, "2026-12-26T09:00:00Z", 1100, "ghp_AlphaSecret000001"),
        ("beta", False, "2026-12-26T10:00:00Z", 2300, "ghp_BetaSecret0000002"),
    ):
        repo_dir = tmp_path / f"{pid}-repo"
        repo_dir.mkdir()
        proj_dir = ws / "projects" / pid
        proj_dir.mkdir(parents=True)
        (proj_dir / "config.yaml").write_text(
            yaml.safe_dump({"project_name": pid, "repo_path": str(repo_dir)}),
            encoding="utf-8",
        )
        ctx = load_workspace_project_context(ws, pid)
        sp_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
        sp_store.ensure_dirs()
        sp = sp_store.create_spec(
            kind=SpecKind.FIX,
            slug=f"{pid}-fix",
            title=f"{pid} fix",
            target_branch="main",
            owner="alice",
        )
        if merged_retry:
            sp_store.save_spec(sp.model_copy(update={"status": SpecStatus.MERGED}))
        with RuntimeStore(ctx.runtime_db) as st:
            st.create_run(
                RunRecord(
                    id="run-001",
                    spec_id=sp.id,
                    phase=RunPhase.ABORTED,
                    branch_name=f"fc/{sp.id}",
                    target_branch="main",
                    started_at=ts,
                    updated_at=ts,
                    finished_at=ts,
                )
            )
            st.add_step(
                TimelineStep(
                    id=f"step-{pid}-v1",
                    run_id="run-001",
                    round_num=0,
                    kind=StepKind.VERIFY,
                    status=StepStatus.FAILED,
                    summary=f"{pid} verify failed",
                    duration_ms=dur_ms,
                    output_excerpt=f"stderr token={token}",
                    started_at=ts,
                    finished_at=ts,
                    outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
                    local_exit_code=1,
                    duration_measured=True,
                )
            )
            if merged_retry:
                st.create_run(
                    RunRecord(
                        id="run-002",
                        spec_id=sp.id,
                        phase=RunPhase.MERGED,
                        branch_name=f"fc/{sp.id}",
                        target_branch="main",
                        started_at="2026-12-26T11:00:00Z",
                        updated_at="2026-12-26T11:05:00Z",
                        finished_at="2026-12-26T11:05:00Z",
                    )
                )

    with TestClient(create_workspace_app(ws, web_dist_dir=tmp_path / "no-dist")) as client:
        merged_resp = client.get("/api/harness")
        assert merged_resp.status_code == 200
        merged_data = merged_resp.json()
        assert "ghp_AlphaSecret000001" not in merged_resp.text
        assert "ghp_BetaSecret0000002" not in merged_resp.text

        v_cluster = next(
            c for c in merged_data["clusters"] if c["cluster_key"] == "step:verify:verify_failed"
        )
        assert v_cluster["project_id"] is None
        assert v_cluster["count"] == 2
        assert v_cluster["occurrence_count"] == 2
        assert v_cluster["affected_attempts"] == 2
        assert v_cluster["affected_deliveries"] == 2
        assert v_cluster["merged_deliveries"] == 1
        assert v_cluster["measured_ms"] == 3400
        assert v_cluster["measured_count"] == 2
        assert [ev["project_id"] for ev in v_cluster["latest_evidence"]] == ["beta", "alpha"]
        assert all("[REDACTED]" in ev["excerpt"] for ev in v_cluster["latest_evidence"])

        # Per-project CLI-vs-API parity
        alpha_api = client.get("/api/harness", params={"project": "alpha", "owner": "alice"}).json()
        cli_alpha = CliRunner().invoke(
            cli_app,
            [
                "harness",
                "diagnose",
                "--path",
                str(ws),
                "--project",
                "alpha",
                "--owner",
                "alice",
                "--json",
            ],
        )
        assert cli_alpha.exit_code == 0, cli_alpha.stdout
        assert json.loads(cli_alpha.stdout) == alpha_api


def test_harness_api_recovers_superseded_gate_reasons_single_and_multi_project(
    tmp_path: Path,
) -> None:
    """FIX-031: read-only /api/harness (single & multi-project) surfaces recovered gate reasons."""
    import json

    from fastapi.testclient import TestClient
    from forgecruise.cli.main import app as cli_app
    from forgecruise.models import StepKind, StepOutcomeCode, StepStatus, TimelineStep
    from typer.testing import CliRunner

    # 1. Single-project read-only /api/harness + CLI parity
    single_repo = create_demo_workspace(tmp_path / "single")
    cfg = load_config(single_repo, apply_overrides=False)
    sp_store = FilesystemSpecStore(specs_root_path(single_repo, cfg), repo_root=single_repo)
    sp_cb = sp_store.create_spec(
        kind=SpecKind.FIX,
        slug="legacy-cb-recovery",
        title="Legacy CB recovery",
        target_branch="main",
        owner="alice",
    )
    sp_pb = sp_store.create_spec(
        kind=SpecKind.FIX,
        slug="legacy-pb-recovery",
        title="Legacy PB recovery",
        target_branch="main",
        owner="alice",
    )
    with RuntimeStore(runtime_db_path(single_repo)) as st:
        st.create_run(
            RunRecord(
                id="run-leg-cb",
                spec_id=sp_cb.id,
                phase=RunPhase.ABORTED,
                branch_name=f"fc/{sp_cb.id}",
                target_branch="main",
                needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                pause_revision=1,
                status_reason="Superseded by human retry.",
                started_at="2026-12-28T09:00:00Z",
                updated_at="2026-12-28T09:05:00Z",
                finished_at="2026-12-28T09:05:00Z",
            )
        )
        st.add_step(
            TimelineStep(
                id="st-leg-cb-v",
                run_id="run-leg-cb",
                round_num=2,
                kind=StepKind.VERIFY,
                status=StepStatus.FAILED,
                summary="pytest failed",
                output_excerpt="",
                outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
                local_exit_code=1,
                duration_measured=True,
            )
        )
        st.append_event(
            "run.needs_human",
            "pytest failed with exit code 1 in test_orders.py",
            spec_id=sp_cb.id,
            run_id="run-leg-cb",
            payload={"gate": "circuit_breaker_tripped", "pause_revision": 1},
        )

        st.create_run(
            RunRecord(
                id="run-leg-pb",
                spec_id=sp_pb.id,
                phase=RunPhase.ABORTED,
                branch_name=f"fc/{sp_pb.id}",
                target_branch="main",
                needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                pause_revision=1,
                status_reason="Superseded by human retry.",
                started_at="2026-12-28T09:10:00Z",
                updated_at="2026-12-28T09:15:00Z",
                finished_at="2026-12-28T09:15:00Z",
            )
        )
        st.append_event(
            "run.needs_human",
            "Touched protected_paths without authorization: .github/workflows/ci.yml",
            spec_id=sp_pb.id,
            run_id="run-leg-pb",
            payload={"gate": "path_boundary_violation", "pause_revision": 1},
        )

    with TestClient(create_app(single_repo, web_dist_dir=tmp_path / "no-dist")) as client:
        resp = client.get("/api/harness", params={"owner": "alice"})
        assert resp.status_code == 200
        single_data = resp.json()
        clusters_by_key = {c["cluster_key"]: c for c in single_data["clusters"]}
        cb_c = clusters_by_key["gate:circuit_breaker:verify"]
        pb_c = clusters_by_key["gate:path_boundary_violation"]
        assert cb_c["sample_title"] == "pytest failed with exit code 1 in test_orders.py"
        assert cb_c["latest_evidence"][0]["summary"] == (
            "pytest failed with exit code 1 in test_orders.py"
        )
        assert cb_c["latest_evidence"][0]["excerpt"] == (
            "pytest failed with exit code 1 in test_orders.py"
        )
        assert (
            pb_c["sample_title"]
            == "Touched protected_paths without authorization: .github/workflows/ci.yml"
        )
        assert "Superseded by human retry." not in json.dumps(single_data)
        assert any(
            "pytest failed with exit code 1 in test_orders.py" in s["evidence"]
            for s in single_data["suggestions"]
        )
        assert any(".github/workflows/ci.yml" in s["evidence"] for s in single_data["suggestions"])

        cli_res = CliRunner().invoke(
            cli_app,
            ["harness", "diagnose", "--path", str(single_repo), "--owner", "alice", "--json"],
        )
        assert cli_res.exit_code == 0, cli_res.stdout
        assert json.loads(cli_res.stdout) == single_data

    # 2. Multi-project /api/harness parity with identical run_id (`run-001`) across projects
    ws = tmp_path / "multi-superseded-ws"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))

    for pid, msg in (
        ("alpha", "Alpha verify failure in test_alpha.py"),
        ("beta", "Beta boundary failure on .github/workflows/beta.yml"),
    ):
        repo_dir = tmp_path / f"{pid}-superseded-repo"
        repo_dir.mkdir()
        proj_dir = ws / "projects" / pid
        proj_dir.mkdir(parents=True)
        (proj_dir / "config.yaml").write_text(
            yaml.safe_dump({"project_name": pid, "repo_path": str(repo_dir)}),
            encoding="utf-8",
        )
        ctx = load_workspace_project_context(ws, pid)
        p_spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
        p_spec_store.ensure_dirs()
        p_spec = p_spec_store.create_spec(
            kind=SpecKind.FIX,
            slug=f"{pid}-legacy",
            title=f"{pid} legacy",
            target_branch="main",
            owner="alice",
        )
        gate = (
            NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
            if pid == "alpha"
            else NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        )
        with RuntimeStore(ctx.runtime_db) as st:
            st.create_run(
                RunRecord(
                    id="run-001",
                    spec_id=p_spec.id,
                    phase=RunPhase.ABORTED,
                    branch_name=f"fc/{p_spec.id}",
                    target_branch="main",
                    needs_human_gate=gate,
                    pause_revision=1,
                    status_reason="Superseded by human retry.",
                )
            )
            st.append_event(
                "run.needs_human",
                msg,
                spec_id=p_spec.id,
                run_id="run-001",
                payload={"gate": gate.value, "pause_revision": 1},
            )

    with TestClient(create_workspace_app(ws, web_dist_dir=tmp_path / "no-dist")) as client:
        merged = client.get("/api/harness").json()
        assert "Superseded by human retry." not in json.dumps(merged)
        m_clusters = {c["cluster_key"]: c for c in merged["clusters"]}
        assert m_clusters["gate:circuit_breaker:unknown"]["sample_title"] == (
            "Alpha verify failure in test_alpha.py"
        )
        assert m_clusters["gate:path_boundary_violation"]["sample_title"] == (
            "Beta boundary failure on .github/workflows/beta.yml"
        )
        assert any(
            "Alpha verify failure in test_alpha.py" in s["evidence"] for s in merged["suggestions"]
        )
        assert any(
            "Beta boundary failure on .github/workflows/beta.yml" in s["evidence"]
            for s in merged["suggestions"]
        )

        alpha_only = client.get("/api/harness", params={"project": "alpha"}).json()
        beta_only = client.get("/api/harness", params={"project": "beta"}).json()
        assert alpha_only["clusters"][0]["sample_title"] == (
            "Alpha verify failure in test_alpha.py"
        )
        assert beta_only["clusters"][0]["sample_title"] == (
            "Beta boundary failure on .github/workflows/beta.yml"
        )


def test_harness_multi_project_lesson_health_aggregation_and_redaction_parity(
    tmp_path: Path,
) -> None:
    """FEAT-069: Multi-project GET /api/harness aggregates lesson_health with redaction & scope."""
    import json

    import yaml
    from fastapi.testclient import TestClient
    from forgecruise.cli.main import app as cli_app
    from forgecruise.config import (
        HostKind,
        RunnerKind,
        WorkspaceConfig,
        load_workspace_project_context,
        save_workspace_config,
    )
    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.models import (
        FindingSeverity,
        Lesson,
        LessonStatus,
        ReviewFinding,
        StepKind,
        StepOutcomeCode,
        StepStatus,
        TimelineStep,
    )
    from typer.testing import CliRunner

    ws = tmp_path / "multi-lesson-health-ws"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))

    secret_token = "ghp_" + "LessonPromoSecret123456"
    for pid, create_db in (("alpha", True), ("beta", False)):
        repo_dir = tmp_path / f"{pid}-repo"
        repo_dir.mkdir()
        proj_dir = ws / "projects" / pid
        proj_dir.mkdir(parents=True)
        (proj_dir / "config.yaml").write_text(
            yaml.safe_dump({"project_name": pid, "repo_path": str(repo_dir)}),
            encoding="utf-8",
        )
        ctx = load_workspace_project_context(ws, pid)
        sp_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
        sp_store.ensure_dirs()
        sp = sp_store.create_spec(
            kind=SpecKind.FIX,
            slug=f"{pid}-fix",
            title=f"{pid} fix",
            target_branch="main",
            owner="alice",
            allowed_paths=["app/"],
        )
        les_store = FilesystemLessonStore(ctx.lessons_dir)
        les_store.save_lesson(
            Lesson(
                id="LES-001",
                title=f"{pid} lesson",
                status=LessonStatus.ACTIVE,
                applies_to_kinds=[SpecKind.FIX],
                path_globs=["app/**"],
                cue="Editing app",
                guidance="Keep clean.",
                target_categories=["security"],
                promotion_target=f"tests/test_{pid}.py?token={secret_token}",
            )
        )
        if create_db:
            with RuntimeStore(ctx.runtime_db) as st:
                st.create_run(
                    RunRecord(
                        id="run-001",
                        spec_id=sp.id,
                        phase=RunPhase.MERGED,
                        branch_name=f"fc/{sp.id}",
                        target_branch="main",
                        lessons_used=["LES-001"],
                    )
                )
                st.add_step(
                    TimelineStep(
                        id="step-a-code",
                        run_id="run-001",
                        round_num=0,
                        kind=StepKind.CODING,
                        status=StepStatus.PASSED,
                        summary="coded",
                        lessons_injected=["LES-001"],
                    )
                )
                st.add_step(
                    TimelineStep(
                        id="step-a-rev",
                        run_id="run-001",
                        round_num=0,
                        kind=StepKind.REVIEW,
                        status=StepStatus.FAILED,
                        outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
                        summary="blocked",
                    )
                )
                st.add_findings(
                    [
                        ReviewFinding(
                            id="f-a-1",
                            run_id="run-001",
                            round_num=0,
                            severity=FindingSeverity.MAJOR,
                            category="security",
                            file_path="app/core.py",
                            title="Security issue",
                        )
                    ]
                )

    with TestClient(create_workspace_app(ws, web_dist_dir=tmp_path / "no-dist")) as client:
        merged_resp = client.get("/api/harness")
        assert merged_resp.status_code == 200
        assert secret_token not in merged_resp.text
        merged = merged_resp.json()
        by_proj = {item["project_id"]: item for item in merged["lesson_health"]}
        assert set(by_proj) == {"alpha", "beta"}
        assert by_proj["alpha"]["evidence_scope"] == "project"
        assert by_proj["alpha"]["inject_runs_count"] == 1
        assert by_proj["alpha"]["reviewed_inject_runs_count"] == 1
        assert by_proj["alpha"]["recurrence_runs_count"] == 1
        assert by_proj["alpha"]["recurrence_rate"] == 1.0
        assert by_proj["beta"]["evidence_scope"] == "unavailable"
        assert by_proj["beta"]["recurrence_rate"] is None

        # Owner-filtered scope sets evidence_scope="owner_filtered" for alpha.
        owner_alpha = client.get(
            "/api/harness", params={"project": "alpha", "owner": "alice"}
        ).json()
        assert owner_alpha["lesson_health"][0]["evidence_scope"] == "owner_filtered"

        # Single-project CLI vs API parity including lesson_health.
        cli_alpha = CliRunner().invoke(
            cli_app,
            ["harness", "diagnose", "--path", str(ws), "--project", "alpha", "--json"],
        )
        assert cli_alpha.exit_code == 0, cli_alpha.stdout
        api_alpha = client.get("/api/harness", params={"project": "alpha"}).json()
        assert json.loads(cli_alpha.stdout) == api_alpha

    # Separate unknown-path negative check: missing file_path neither attributes recurrence
    # nor fabricates clean reviewed observation.
    import sqlite3

    alpha_ctx = load_workspace_project_context(ws, "alpha")
    with sqlite3.connect(alpha_ctx.runtime_db) as db:
        db.execute("UPDATE review_findings SET file_path = NULL WHERE id = 'f-a-1'")
    with TestClient(create_workspace_app(ws, web_dist_dir=tmp_path / "no-dist")) as client:
        unk_alpha = client.get("/api/harness", params={"project": "alpha"}).json()
        h_unk = unk_alpha["lesson_health"][0]
        assert h_unk["inject_runs_count"] == 1
        assert h_unk["reviewed_inject_runs_count"] == 0
        assert h_unk["recurrence_runs_count"] is None


def test_api_exposes_boundary_pause_digest_and_ro_v7_fallback(temp_repo: Path) -> None:
    """GET /api/specs exposes full-path pause_digest; mode=ro serves v7 DBs cleanly."""
    from forgecruise.models import (
        NeedsHumanGate,
        PathBoundaryCheck,
        RunPhase,
        RunRecord,
        SpecKind,
        compute_boundary_pause_digest,
    )

    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="api-pause-digest",
        title="API pause digest test",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    db_path = temp_repo / ".forgecruise" / "state" / "runtime.db"
    offending = [f"extra/f_{i:02d}.py" for i in range(25)]
    with RuntimeStore(db_path) as store:
        store.sync_specs(spec_store.list_specs(include_archived=True))
        paused = store.create_run(
            RunRecord(
                id="run-001",
                spec_id=spec.id,
                phase=RunPhase.NEEDS_HUMAN,
                branch_name=f"fc/{spec.id}-api-pause-digest",
                target_branch="main",
                base_sha="1" * 40,
                head_sha="2" * 40,
                needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                status_reason="Outside allowed paths",
                pause_revision=1,
                boundary_check=PathBoundaryCheck(
                    passed=False,
                    changed_files=offending,
                    outside_allowed=offending,
                    reason="Outside allowed paths",
                ),
            )
        )
        expected_digest = compute_boundary_pause_digest(paused)
        assert expected_digest is not None

    from fastapi.testclient import TestClient

    app = create_app(temp_repo)
    with TestClient(app) as client:
        resp = client.get("/api/specs")
        assert resp.status_code == 200
        items = resp.json()
        matched = [item for item in items if item["id"] == spec.id]
        assert len(matched) == 1
        bp = matched[0]["boundary_pause"]
        assert bp is not None
        assert bp["offending_count"] == 25
        assert len(bp["offending_paths"]) == 20
        assert bp["pause_digest"] == expected_digest


def test_api_spec_controls_projection_v7_ro_fallback_and_control_sse(
    tmp_path: Path,
) -> None:
    """FEAT-080: SpecView control fields, redaction, v7 mode=ro fallback, and control SSE events."""
    import sqlite3

    from fastapi.testclient import TestClient
    from forgecruise.config import ProjectConfig, save_config
    from forgecruise.models import PathBoundaryCheck, compute_boundary_pause_digest
    from forgecruise.projections import build_spec_views

    # 1. v8 repo: live spec_controls projection, redaction, zero RunRecord mutation, SSE, OpenAPI
    repo = tmp_path / "ctrl-v8-repo"
    repo.mkdir()
    save_config(repo, ProjectConfig(project_name="ctrl-v8", default_branch="main"))
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="control-visibility",
        title="Control visibility spec",
        target_branch="main",
        owner="alice",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    other_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="other-owner",
        title="Other owner spec",
        target_branch="main",
        owner="bob",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(other_spec.id)

    db_path = runtime_db_path(repo)
    secret_reason = "Freeze pending token ghp_HoldSecretToken1234567890"
    secret_actor = "ops-Bearer superSecretActorToken99"
    with RuntimeStore(db_path) as writer:
        writer.sync_specs(spec_store.list_specs(include_archived=True))
        paused_run = writer.create_run(
            RunRecord(
                id="run-001",
                spec_id=spec.id,
                phase=RunPhase.NEEDS_HUMAN,
                branch_name=f"fc/{spec.id}-control-visibility",
                target_branch="main",
                base_sha="a" * 40,
                head_sha="b" * 40,
                pr_number=42,
                pr_url="https://github.com/org/repo/pull/42",
                needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                status_reason="Outside allowed paths",
                pause_revision=1,
                boundary_check=PathBoundaryCheck(
                    passed=False,
                    changed_files=["extra/unauthorized.py"],
                    outside_allowed=["extra/unauthorized.py"],
                    reason="Outside allowed paths",
                ),
            )
        )
        expected_digest = compute_boundary_pause_digest(paused_run)
        assert expected_digest is not None
        run_before = writer.get_run("run-001")

        writer.apply_spec_hold(
            spec_id=spec.id,
            held=True,
            reason=secret_reason,
            actor=secret_actor,
            run_id="run-001",
        )
        writer.apply_spec_verify_profile(
            spec_id=spec.id,
            profile_name="full-suite",
            validator=lambda _cur: (None, -1, 50, True),
            actor="alice",
            run_id="run-001",
        )
        # Ensure historical RunRecord row was NOT mutated by control operations.
        assert writer.get_run("run-001") == run_before

    ro_store = RuntimeStore(db_path, read_only=True)
    write_attempts: list[tuple[int, str | None, str | None]] = []
    disallowed_actions = {
        sqlite3.SQLITE_INSERT,
        sqlite3.SQLITE_UPDATE,
        sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_CREATE_TABLE,
        sqlite3.SQLITE_CREATE_INDEX,
        sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_DROP_TABLE,
    }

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

    ro_store._conn.set_authorizer(_ro_authorizer)  # noqa: SLF001
    try:
        app = create_app(repo, store=ro_store, web_dist_dir=tmp_path / "no-dist")
        schema = app.openapi()
        for route_path, methods_map in schema.get("paths", {}).items():
            assert {m.lower() for m in methods_map} == {"get"}, route_path
        spec_view_props = schema["components"]["schemas"]["SpecView"]["properties"]
        for field_name in ("held", "hold_reason", "held_by", "forced_verify_profile"):
            assert field_name in spec_view_props
        pause_props = schema["components"]["schemas"]["BoundaryPauseSummary"]["properties"]
        assert "pause_digest" in pause_props

        with TestClient(app) as client:
            specs_resp = client.get("/api/specs")
            assert specs_resp.status_code == 200
            assert "ghp_HoldSecretToken1234567890" not in specs_resp.text
            assert "superSecretActorToken99" not in specs_resp.text
            by_id = {item["id"]: item for item in specs_resp.json()}

            held_view = by_id[spec.id]
            assert held_view["held"] is True
            assert "[REDACTED]" in held_view["hold_reason"]
            assert "[REDACTED]" in held_view["held_by"]
            assert held_view["forced_verify_profile"] == "full-suite"
            assert held_view["boundary_pause"]["pause_digest"] == expected_digest

            other_view = by_id[other_spec.id]
            assert other_view["held"] is False
            assert other_view["hold_reason"] is None
            assert other_view["held_by"] is None
            assert other_view["forced_verify_profile"] is None

            single_resp = client.get(f"/api/specs/{spec.id}")
            assert single_resp.status_code == 200
            assert single_resp.json()["held"] is True
            assert single_resp.json()["forced_verify_profile"] == "full-suite"

            # Emit run.held, run.verify_profile_escalated, and run.unheld externally and
            # verify /api/events streams all three strictly in mode=ro with owner filtering.
            watermark = client.get("/api/overview").json()["latest_event_id"]
            with RuntimeStore(db_path) as ext_writer:
                ext_writer.apply_spec_hold(
                    spec_id=spec.id,
                    held=False,
                    actor="alice",
                    run_id="run-001",
                )
                ext_writer.apply_spec_hold(
                    spec_id=spec.id,
                    held=True,
                    reason="Second freeze",
                    actor="alice",
                    run_id="run-001",
                )
                ext_writer.apply_spec_verify_profile(
                    spec_id=spec.id,
                    profile_name="release-gate",
                    validator=lambda _cur: ("full-suite", 50, 90, True),
                    actor="alice",
                    run_id="run-001",
                )

            app.state.runtime.poll_once()
            with client.stream(
                "GET",
                "/api/events",
                params={"since_id": watermark, "max_events": 3, "owner": "alice"},
            ) as sse_resp:
                assert sse_resp.status_code == 200
                body = "".join(sse_resp.iter_text())
            assert "event: run.unheld" in body
            assert "event: run.held" in body
            assert "event: run.verify_profile_escalated" in body

            after_unhold_check = client.get(f"/api/specs/{spec.id}").json()
            assert after_unhold_check["held"] is True
            assert after_unhold_check["hold_reason"] == "Second freeze"
            assert after_unhold_check["held_by"] == "alice"
            assert after_unhold_check["forced_verify_profile"] == "release-gate"

        assert write_attempts == [], f"Unexpected write attempts on mode=ro: {write_attempts}"
    finally:
        ro_store._conn.set_authorizer(None)  # noqa: SLF001
        ro_store.close()

    # 2. Authentic v7 SQLite DB (no spec_controls table): clean mode=ro degradation with zero writes
    v7_repo = tmp_path / "ctrl-v7-repo"
    v7_repo.mkdir()
    save_config(v7_repo, ProjectConfig(project_name="ctrl-v7", default_branch="main"))
    v7_spec_store = FilesystemSpecStore(v7_repo / "specs", repo_root=v7_repo)
    v7_spec_store.ensure_dirs()
    v7_spec = v7_spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="v7-fallback",
        title="v7 fallback spec",
        target_branch="main",
        allowed_paths=["app/"],
    )
    v7_spec_store.mark_ready(v7_spec.id)

    v7_db = runtime_db_path(v7_repo)
    with RuntimeStore(v7_db) as seed_store:
        seed_store.sync_specs(v7_spec_store.list_specs(include_archived=True))
        seed_store.create_run(
            RunRecord(
                id="run-v7-001",
                spec_id=v7_spec.id,
                phase=RunPhase.NEEDS_HUMAN,
                branch_name=f"fc/{v7_spec.id}-v7-fallback",
                target_branch="main",
                base_sha="1" * 40,
                head_sha="2" * 40,
                needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                status_reason="Outside allowed paths",
                pause_revision=1,
                boundary_check=PathBoundaryCheck(
                    passed=False,
                    changed_files=["other/file.py"],
                    outside_allowed=["other/file.py"],
                    reason="Outside allowed paths",
                ),
            )
        )
    # Downgrade DB to authentic v7 state (drop spec_controls + v8 index, set user_version = 7).
    raw_v7 = sqlite3.connect(str(v7_db))
    try:
        raw_v7.execute("DROP TABLE spec_controls")
        raw_v7.execute("DROP INDEX IF EXISTS idx_control_intents_request_id")
        raw_v7.execute("PRAGMA user_version = 7;")
        raw_v7.commit()
    finally:
        raw_v7.close()

    # 2a. Default create_app(v7_repo) reports migration_required and degrades SpecView cleanly.
    with TestClient(create_app(v7_repo, web_dist_dir=tmp_path / "no-dist")) as client:
        ov_v7 = client.get("/api/overview").json()
        assert ov_v7["runtime_status"] == "migration_required"
        v7_specs = client.get("/api/specs").json()
        assert len(v7_specs) == 1
        assert v7_specs[0]["held"] is False
        assert v7_specs[0]["hold_reason"] is None
        assert v7_specs[0]["held_by"] is None
        assert v7_specs[0]["forced_verify_profile"] is None

    # 2b. Direct mode=ro RuntimeStore on v7 DB degrades build_spec_views & API without writes.
    v7_ro = RuntimeStore(v7_db, read_only=True)
    v7_writes: list[tuple[int, str | None, str | None]] = []

    def _v7_authorizer(
        action: int,
        arg1: str | None,
        arg2: str | None,
        _db: str | None,
        _trigger: str | None,
    ) -> int:
        if action in disallowed_actions:
            v7_writes.append((action, arg1, arg2))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    v7_ro._conn.set_authorizer(_v7_authorizer)  # noqa: SLF001
    try:
        direct_views = build_spec_views(v7_ro, v7_spec_store.list_specs(include_archived=True))
        assert len(direct_views) == 1
        assert direct_views[0].held is False
        assert direct_views[0].hold_reason is None
        assert direct_views[0].held_by is None
        assert direct_views[0].forced_verify_profile is None
        assert direct_views[0].boundary_pause is not None
        assert direct_views[0].boundary_pause.pause_digest is not None

        with TestClient(
            create_app(v7_repo, store=v7_ro, web_dist_dir=tmp_path / "no-dist")
        ) as client:
            resp = client.get(f"/api/specs/{v7_spec.id}")
            assert resp.status_code == 200
            data = resp.json()
            assert data["held"] is False
            assert data["hold_reason"] is None
            assert data["held_by"] is None
            assert data["forced_verify_profile"] is None
            assert data["boundary_pause"]["pause_digest"] == (
                direct_views[0].boundary_pause.pause_digest
            )

        assert v7_writes == []
    finally:
        v7_ro._conn.set_authorizer(None)  # noqa: SLF001
        v7_ro.close()

    with sqlite3.connect(str(v7_db)) as verify_v7:
        assert int(verify_v7.execute("PRAGMA user_version;").fetchone()[0]) == 7


def test_api_redacts_research_contract_fields_and_degrades_on_v8_ro_db(
    tmp_path: Path,
    temp_repo: Path,
) -> None:
    import sqlite3

    from fastapi.testclient import TestClient
    from forgecruise.config import ProjectConfig
    from forgecruise.models import SpecContract, SpecStatus
    from forgecruise.research.models import (
        FeasibilityTask,
        ResearchBudget,
        ResearchContract,
    )

    repo = temp_repo
    save_config(repo, ProjectConfig(project_name="api-research"))
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    secret_tok = "ghp_0123456789abcdef0123456789"
    research_spec = SpecContract(
        id="SPIKE-083",
        slug="secret-research",
        title="Secret research",
        kind=SpecKind.SPIKE,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=True,
        spec_approved=True,
        research=ResearchContract(
            version=1,
            question=f"Does {secret_tok} authenticate?",
            backend="sandbox-local",
            policy_sha="a" * 64,
            budget=ResearchBudget(wall_seconds=300),
            task=FeasibilityTask(
                mode="C",
                baseline_h0=f"Baseline with {secret_tok}",
                intervention_h1="Clean intervention",
                falsifier="Falsifier text",
                evaluation_plan_sha="b" * 64,
            ),
        ),
        body_markdown="## Goal\nCheck redaction.\n",
    )
    spec_store.save_spec(research_spec)

    db_path = repo / ".forgecruise" / "state" / "runtime.db"
    with RuntimeStore(db_path) as store:
        store.sync_specs(spec_store.list_specs(include_archived=True))

    with TestClient(create_app(repo, web_dist_dir=tmp_path / "no-dist")) as client:
        listed = client.get("/api/specs").json()
        assert len(listed) == 1
        assert secret_tok not in listed[0]["research"]["question"]
        assert "[REDACTED]" in listed[0]["research"]["question"]
        assert secret_tok not in listed[0]["research"]["task"]["baseline_h0"]

        detail = client.get("/api/specs/SPIKE-083").json()
        assert secret_tok not in detail["research"]["question"]
        assert "[REDACTED]" in detail["research"]["task"]["baseline_h0"]

    # Downgrade DB to authentic v8 and verify read-only API reports migration_required safely.
    with sqlite3.connect(str(db_path)) as raw_v8:
        raw_v8.execute("PRAGMA foreign_keys=OFF;")
        for tbl in (
            "research_outbox",
            "research_decisions",
            "research_budget_ledger",
            "research_trials",
            "research_attempts",
        ):
            raw_v8.execute(f"DROP TABLE IF EXISTS {tbl}")
        for col in ("research_json", "provenance_from", "seed_binding_json"):
            raw_v8.execute(f"ALTER TABLE specs_index DROP COLUMN {col}")
        raw_v8.execute("PRAGMA user_version = 8;")
        raw_v8.commit()

    with TestClient(create_app(repo, web_dist_dir=tmp_path / "no-dist")) as client:
        overview = client.get("/api/overview").json()
        assert overview["runtime_status"] == "migration_required"
        specs_v8 = client.get("/api/specs").json()
        assert len(specs_v8) == 1
        assert secret_tok not in specs_v8[0]["research"]["question"]

    with sqlite3.connect(str(db_path)) as verify_v8:
        assert int(verify_v8.execute("PRAGMA user_version;").fetchone()[0]) == 8


def test_research_redaction_across_list_detail_sse_and_markdown(
    tmp_path: Path,
    temp_repo: Path,
) -> None:
    """FEAT-088 mandatory test: sentinel secrets and host paths redacted across all surfaces."""
    from fastapi.testclient import TestClient
    from forgecruise.config import ProjectConfig
    from forgecruise.models import SpecContract, SpecStatus
    from forgecruise.research.models import (
        ExperimentTrial,
        FeasibilityTask,
        ResearchBudget,
        ResearchContract,
    )

    repo = temp_repo
    save_config(repo, ProjectConfig(project_name="research-redact"))
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)

    sentinel_tok = "ghp_" + "ResearchSentinelSecretToken123456"
    sentinel_bearer = "Bearer " + "super_secret_research_bearer_999"
    sentinel_pem = (
        "-----BEGIN " + "PRIVATE KEY-----\nMIIBVQIBADANBgkqhkiG9w0\n-----END " + "PRIVATE KEY-----"
    )
    sentinel_host_path = "/" + "home" + "/alice/private-secrets/dataset.csv"
    sentinel_file_uri = "file:///var/run/secrets/token.txt"

    research_spec = SpecContract(
        id="SPIKE-088",
        slug="redact-research-surfaces",
        title=f"Check {sentinel_tok} at {sentinel_host_path}",
        kind=SpecKind.SPIKE,
        status=SpecStatus.READY,
        target_branch="main",
        owner="alice",
        spec_review=True,
        spec_approved=True,
        research=ResearchContract(
            version=1,
            question=f"Does {sentinel_tok} leak {sentinel_host_path}?",
            backend="sandbox-local",
            policy_sha="a" * 64,
            budget=ResearchBudget(wall_seconds=300, trials=10),
            task=FeasibilityTask(
                mode="C",
                baseline_h0=f"Baseline from {sentinel_host_path} ({sentinel_bearer})",
                intervention_h1=f"Intervention reading {sentinel_file_uri}",
                falsifier=f"Falsifier with {sentinel_tok}",
                evaluation_plan_sha="b" * 64,
            ),
        ),
        body_markdown=f"## Goal\nInspect {sentinel_host_path} with {sentinel_tok}.\n",
    )
    spec_store.save_spec(research_spec)

    db_path = repo / ".forgecruise" / "state" / "runtime.db"
    with RuntimeStore(db_path) as store:
        store.sync_specs(spec_store.list_specs(include_archived=True))
        claimed = store.claim_research_attempt(
            project_id="research-redact",
            spec_id="SPIKE-088",
            spec_sha=compute_spec_sha(spec_store.get_spec("SPIKE-088")),
            base_oid="2" * 40,
            policy_sha="a" * 64,
            backend="sandbox-local",
            budget=ResearchBudget(wall_seconds=300, trials=10),
            branch_name="fc/research-SPIKE-088",
            target_branch="main",
        )
        assert claimed is not None
        run, att = claimed
        store.record_research_trial(
            attempt_id=att.attempt_id,
            project_id="research-redact",
            spec_id="SPIKE-088",
            run_id=run.id,
            trial=ExperimentTrial(
                trial_id="trial-01",
                seq=1,
                state="completed",
                claimed_score=0.91,
                seed=7,
            ),
            seq_hash="3" * 64,
            owner="alice",
        )
        # Inject raw report_excerpt containing multiline PEM + host path + repo path + markdown img
        raw_md = (
            f"# Report\n\nLoaded {sentinel_host_path} and {repo}/secret.txt and "
            f"{sentinel_file_uri}.\n\nToken: {sentinel_tok}\n\n{sentinel_pem}\n\n"
            "![leak](https://evil.example/pixel.png)\n"
        )
        paused = store.record_research_audit_and_pause(
            attempt_id=att.attempt_id,
            epoch=att.epoch,
            run_id=run.id,
            project_id="research-redact",
            spec_id="SPIKE-088",
            owner="alice",
            bundle_sha="4" * 64,
            audit_sha="5" * 64,
            auditor_report_sha="6" * 64,
            skeptic_report_sha="7" * 64,
            verdict_payload={
                "finding": "supported",
                "rationale": f"Verified {sentinel_host_path} with {sentinel_bearer}",
                "reusable_patch": True,
                "admissible_actions": ["PROMOTE", "REWRITE", "DROP", "DEFER"],
                "integrity_errors": [f"Ignored path {sentinel_file_uri}"],
                "auditor_summary": f"Auditor checked {sentinel_host_path} ({sentinel_tok})",
                "skeptic_summary": f"Skeptic checked {repo}/internal.log",
                "skeptic_agrees": True,
                "evidence_audit_complete": True,
                "report_excerpt": raw_md,
            },
            reason=f"Audit finished at {sentinel_host_path} with {sentinel_tok}",
            suggested_cli="forgecruise research preview SPIKE-088 --action promote --to feat",
            finding="supported",
            admissible_actions=["PROMOTE", "REWRITE", "DROP", "DEFER"],
        )
        assert paused is not None
        assert sentinel_host_path not in paused[0].status_reason
        store.commit_research_decision(
            attempt_id=att.attempt_id,
            epoch=att.epoch,
            expected_revision=0,
            decision_sha="8" * 64,
            action="DEFER",
            target_kind=None,
            actor="alice",
            reason=f"Deferring check of {sentinel_host_path} ({sentinel_tok})",
            verdict_json='{"finding":"supported"}',
            rendered_digests={},
            outbox_rows=[],
            project_id="research-redact",
            spec_id="SPIKE-088",
            run_id=run.id,
            owner="alice",
        )
        # Also test a raw SSE research event with a host path in payload
        store.append_event(
            "research.trial_recorded",
            f"Trial logged at {sentinel_host_path} using {sentinel_tok}",
            spec_id="SPIKE-088",
            run_id=run.id,
            payload={
                "owner": "alice",
                "attempt_id": att.attempt_id,
                "trial_id": f"t-{sentinel_tok}",
                "note": f"file={sentinel_file_uri} repo={repo}/x.py",
            },
        )

    sentinels = [
        sentinel_tok,
        "super_secret_research_bearer_999",
        "MIIBVQIBADANBgkqhkiG9w0",
        sentinel_host_path,
        sentinel_file_uri,
        str(repo),
    ]

    with TestClient(
        create_app(repo, web_dist_dir=tmp_path / "no-dist", poll_interval_sec=60.0)
    ) as client:
        # 1. List surface (/api/specs)
        list_resp = client.get("/api/specs")
        assert list_resp.status_code == 200
        list_text = list_resp.text
        for s in sentinels:
            assert s not in list_text, f"Sentinel {s!r} leaked in /api/specs"
        listed = list_resp.json()
        assert listed[0]["research_summary"]["attempt_id"] == att.attempt_id
        assert listed[0]["active_gate"] == "research_decision_required"
        assert listed[0]["needs_you"] is True

        # 2. Spec detail surface (/api/specs/{id})
        spec_resp = client.get("/api/specs/SPIKE-088")
        assert spec_resp.status_code == 200
        for s in sentinels:
            assert s not in spec_resp.text, f"Sentinel {s!r} leaked in /api/specs/SPIKE-088"

        # 3. Research detail & Markdown report_excerpt surface (/api/specs/{id}/research)
        res_resp = client.get("/api/specs/SPIKE-088/research")
        assert res_resp.status_code == 200
        for s in sentinels:
            assert s not in res_resp.text, f"Sentinel {s!r} leaked in /api/specs/SPIKE-088/research"
        res_json = res_resp.json()
        assert "[REDACTED]" in res_json["report_excerpt"]
        assert "[REDACTED_PATH]" in res_json["report_excerpt"]
        assert "[REDACTED_PATH]" in res_json["contract_summary"]["baseline_h0"]
        assert "[REDACTED_PATH]" in res_json["audit_summary"]["auditor_summary"]
        assert "[REDACTED_PATH]" in res_json["decision_history"][0]["reason"]

        # 4. SSE surface (/api/events)
        sse_lines: list[str] = []
        with client.stream("GET", "/api/events", params={"since_id": 0, "max_events": 5}) as stream:
            assert stream.status_code == 200
            for chunk in stream.iter_text():
                sse_lines.append(chunk)
        sse_text = "".join(sse_lines)
        assert "event: research.trial_recorded" in sse_text
        assert "event: research.audited" in sse_text
        assert "event: research.decided" in sse_text
        for s in sentinels:
            assert s not in sse_text, f"Sentinel {s!r} leaked in /api/events SSE"


def test_research_detail_attempt_scoping_multiproject_and_v8_ro_fallback(
    tmp_path: Path,
) -> None:
    """Verify multi-project same-ID scoping, historical run_id/attempt_id pinning, and v8 RO."""
    import sqlite3

    from fastapi.testclient import TestClient
    from forgecruise.config import WorkspaceConfig, save_workspace_config
    from forgecruise.models import SpecContract, SpecStatus
    from forgecruise.research.models import (
        ExperimentTrial,
        FeasibilityTask,
        ResearchBudget,
        ResearchContract,
    )

    ws = tmp_path / "ws"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))

    def _seed_project(proj_id: str, question: str) -> tuple[Path, str, str, str, str]:
        repo_dir = tmp_path / f"repo-{proj_id}"
        repo_dir.mkdir(parents=True, exist_ok=True)
        pdir = ws / "projects" / proj_id
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": proj_id,
                    "repo_path": str(repo_dir),
                    "repo_url": f"https://example.com/{proj_id}.git",
                    "host": "local",
                    "runner": "mock",
                    "default_branch": "main",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        ctx = load_workspace_project_context(ws, proj_id)
        spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
        spec_store.save_spec(
            SpecContract(
                id="SPIKE-001",
                slug="shared-id-spike",
                title=f"Research in {proj_id}",
                kind=SpecKind.SPIKE,
                status=SpecStatus.READY,
                target_branch="main",
                owner="alice" if proj_id == "alpha" else "bob",
                spec_review=True,
                spec_approved=True,
                research=ResearchContract(
                    version=1,
                    question=question,
                    backend=f"backend-{proj_id}",
                    policy_sha="a" * 64,
                    budget=ResearchBudget(wall_seconds=120, trials=5),
                    task=FeasibilityTask(
                        mode="C",
                        baseline_h0=f"H0 {proj_id}",
                        intervention_h1=f"H1 {proj_id}",
                        falsifier=f"Falsifier {proj_id}",
                        evaluation_plan_sha="b" * 64,
                    ),
                ),
            )
        )
        db_path = ctx.runtime_db
        with RuntimeStore(db_path) as store:
            store.sync_specs(spec_store.list_specs(include_archived=True))
            # Epoch 1 attempt: cancelled/aborted historical run
            c1 = store.claim_research_attempt(
                project_id=proj_id,
                spec_id="SPIKE-001",
                spec_sha="1" * 64,
                base_oid="2" * 40,
                policy_sha="a" * 64,
                backend=f"backend-{proj_id}",
                budget=ResearchBudget(wall_seconds=120, trials=5),
                branch_name="fc/research-SPIKE-001",
                target_branch="main",
            )
            assert c1 is not None
            run1, att1 = c1
            store.record_research_trial(
                attempt_id=att1.attempt_id,
                project_id=proj_id,
                spec_id="SPIKE-001",
                run_id=run1.id,
                trial=ExperimentTrial(
                    trial_id="t1-old", seq=1, state="completed", claimed_score=0.25
                ),
                seq_hash="c" * 64,
            )
            store.cancel_research_attempt_in_store(
                attempt_id=att1.attempt_id,
                epoch=att1.epoch,
                project_id=proj_id,
                spec_id="SPIKE-001",
                owner=None,
                actor="alice",
                reason="Historical attempt cancelled",
            )

            # Epoch 2 attempt: audited & awaiting Gate #5 decision with a DEFER decision
            c2 = store.claim_research_attempt(
                project_id=proj_id,
                spec_id="SPIKE-001",
                spec_sha=compute_spec_sha(spec_store.get_spec("SPIKE-001")),
                base_oid="2" * 40,
                policy_sha="a" * 64,
                backend=f"backend-{proj_id}",
                budget=ResearchBudget(wall_seconds=120, trials=5),
                branch_name="fc/research-SPIKE-001",
                target_branch="main",
            )
            assert c2 is not None
            run2, att2 = c2
            store.record_research_trial(
                attempt_id=att2.attempt_id,
                project_id=proj_id,
                spec_id="SPIKE-001",
                run_id=run2.id,
                trial=ExperimentTrial(
                    trial_id="t2-new", seq=1, state="completed", claimed_score=0.88
                ),
                seq_hash="d" * 64,
            )
            store.record_research_audit_and_pause(
                attempt_id=att2.attempt_id,
                epoch=att2.epoch,
                run_id=run2.id,
                project_id=proj_id,
                spec_id="SPIKE-001",
                owner=None,
                bundle_sha="4" * 64,
                audit_sha="5" * 64,
                auditor_report_sha="6" * 64,
                skeptic_report_sha="7" * 64,
                verdict_payload={
                    "finding": "supported",
                    "rationale": f"Epoch 2 rationale for {proj_id}",
                    "reusable_patch": True,
                    "admissible_actions": ["PROMOTE", "REWRITE", "DROP", "DEFER"],
                    "evidence_audit_complete": True,
                },
                reason=f"Awaiting decision in {proj_id}",
                suggested_cli=(
                    f"forgecruise research preview SPIKE-001 --action promote "
                    f"--to feat --project {proj_id}"
                ),
                finding="supported",
                admissible_actions=["PROMOTE", "REWRITE", "DROP", "DEFER"],
            )
            store.commit_research_decision(
                attempt_id=att2.attempt_id,
                epoch=att2.epoch,
                expected_revision=0,
                decision_sha=("e" if proj_id == "alpha" else "f") * 64,
                action="DEFER",
                target_kind=None,
                actor="alice",
                reason=f"Epoch 2 defer in {proj_id}",
                verdict_json='{"finding":"supported"}',
                rendered_digests={},
                outbox_rows=[],
                project_id=proj_id,
                spec_id="SPIKE-001",
                run_id=run2.id,
            )
        return db_path, run1.id, att1.attempt_id, run2.id, att2.attempt_id

    alpha_db, a_r1, a_att1, a_r2, a_att2 = _seed_project("alpha", "Alpha question?")
    beta_db, _b_r1, _b_att1, b_r2, b_att2 = _seed_project("beta", "Beta question?")

    with TestClient(
        create_workspace_app(ws, web_dist_dir=tmp_path / "no-dist", poll_interval_sec=60.0)
    ) as client:
        # Overview counts both Gate #5 specs in needs_you_count
        ov = client.get("/api/overview").json()
        assert ov["needs_you_count"] == 2

        # Multi-project same Spec ID isolation via ?project=
        alpha_latest = client.get(
            "/api/specs/SPIKE-001/research", params={"project": "alpha"}
        ).json()
        beta_latest = client.get("/api/specs/SPIKE-001/research", params={"project": "beta"}).json()
        assert alpha_latest["project_id"] == "alpha"
        assert alpha_latest["attempt_id"] == a_att2
        assert alpha_latest["contract_summary"]["question"] == "Alpha question?"
        assert len(alpha_latest["decision_history"]) == 1

        assert beta_latest["project_id"] == "beta"
        assert beta_latest["attempt_id"] == b_att2
        assert beta_latest["contract_summary"]["question"] == "Beta question?"

        # Historical run_id scoping MUST return epoch 1 (zero decisions), NEVER epoch 2's decision!
        hist = client.get(
            "/api/specs/SPIKE-001/research",
            params={"project": "alpha", "run_id": a_r1},
        ).json()
        assert hist["attempt_id"] == a_att1
        assert hist["run_id"] == a_r1
        assert hist["substate"] == "cancelled"
        # The historical attempt predates this spec revision. Its framing is unknown.
        assert hist["title"] == "SPIKE-001"
        assert hist["contract_summary"] is None
        assert hist["observed_replay_summary"] is None
        assert hist["trials"][0]["trial_id"] == "t1-old"
        assert hist["decision_history"] == []

        # Explicit attempt_id scoping works and conflicting run_id+attempt_id fails cleanly (404)
        by_att = client.get(
            "/api/specs/SPIKE-001/research",
            params={"project": "alpha", "attempt_id": a_att1},
        ).json()
        assert by_att["run_id"] == a_r1
        conflict = client.get(
            "/api/specs/SPIKE-001/research",
            params={"project": "alpha", "run_id": a_r2, "attempt_id": a_att1},
        )
        assert conflict.status_code == 404

    # Downgrade beta DB to v8 -> GET /api/specs/SPIKE-001/research?project=beta degrades to 404
    # without migrating beta DB (strict mode=ro).
    with sqlite3.connect(str(beta_db)) as raw_v8:
        raw_v8.execute("PRAGMA foreign_keys=OFF;")
        for tbl in (
            "research_outbox",
            "research_decisions",
            "research_budget_ledger",
            "research_trials",
            "research_attempts",
        ):
            raw_v8.execute(f"DROP TABLE IF EXISTS {tbl}")
        raw_v8.execute("PRAGMA user_version = 8;")
        raw_v8.commit()

    with TestClient(
        create_workspace_app(ws, web_dist_dir=tmp_path / "no-dist", poll_interval_sec=60.0)
    ) as client:
        v8_res = client.get("/api/specs/SPIKE-001/research", params={"project": "beta"})
        assert v8_res.status_code == 404
        v8_specs = client.get("/api/specs", params={"project": "beta"}).json()
        assert v8_specs[0]["research_summary"] is None

    with sqlite3.connect(str(beta_db)) as check_v8:
        assert int(check_v8.execute("PRAGMA user_version;").fetchone()[0]) == 8
    assert alpha_db.is_file()


def test_harness_excludes_all_research_phases_and_aggregates_research_portfolio(
    tmp_path: Path,
) -> None:
    """Delivery KPIs exclude RESEARCHING/NEEDS_HUMAN/ABORTED/RESEARCH_CLOSED research runs."""
    from fastapi.testclient import TestClient
    from forgecruise.config import WorkspaceConfig, WorkspaceContext, save_workspace_config
    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.models import (
        Lesson,
        LessonStatus,
        SpecContract,
        SpecStatus,
        StepKind,
        StepOutcomeCode,
        StepStatus,
        TimelineStep,
    )
    from forgecruise.research.models import (
        ExperimentTrial,
        FeasibilityTask,
        ResearchBudget,
        ResearchContract,
    )

    ws = tmp_path / "ws-kpi"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))

    def _make_contract(q: str) -> ResearchContract:
        return ResearchContract(
            version=1,
            question=q,
            backend="sandbox-local",
            policy_sha="a" * 64,
            budget=ResearchBudget(wall_seconds=100, trials=4),
            task=FeasibilityTask(
                mode="C",
                baseline_h0="H0",
                intervention_h1="H1",
                falsifier="Falsifier",
                evaluation_plan_sha="b" * 64,
            ),
        )

    def _init_proj(proj_id: str) -> WorkspaceContext:
        repo_dir = tmp_path / f"repo-{proj_id}"
        repo_dir.mkdir(parents=True, exist_ok=True)
        pdir = ws / "projects" / proj_id
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": proj_id,
                    "repo_path": str(repo_dir),
                    "repo_url": f"https://example.com/{proj_id}.git",
                    "host": "local",
                    "runner": "mock",
                    "default_branch": "main",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        return load_workspace_project_context(ws, proj_id)

    # Project p1: 1 clean merged delivery run + 4 research runs across ALL phases
    p1_ctx = _init_proj("p1")
    p1_specs = FilesystemSpecStore(p1_ctx.specs_root, repo_root=p1_ctx.control_root)
    p1_specs.save_spec(
        SpecContract(
            id="FEAT-001",
            slug="delivery-p1",
            title="Delivery feature p1",
            kind=SpecKind.FEAT,
            status=SpecStatus.MERGED,
            target_branch="main",
            owner="alice",
        )
    )
    for sid in ("SPIKE-001", "SPIKE-002", "SPIKE-003", "SPIKE-004"):
        p1_specs.save_spec(
            SpecContract(
                id=sid,
                slug=sid.lower(),
                title=f"Research {sid}",
                kind=SpecKind.SPIKE,
                status=SpecStatus.READY,
                target_branch="main",
                owner="alice",
                spec_review=True,
                spec_approved=True,
                research=_make_contract(f"Q for {sid}"),
            )
        )
    p1_lessons = FilesystemLessonStore(p1_ctx.lessons_dir)
    p1_lessons.save_lesson(
        Lesson(
            id="LES-001",
            title="Active research negative lesson",
            status=LessonStatus.ACTIVE,
            path_globs=["app/core.py"],
            cue="cue",
            guidance="guidance",
            review_after_days=90,
            provenance_spec_id="SPIKE-003",
            provenance_audit_sha="a" * 64,
            applicability_condition="Under load",
        )
    )
    p1_lessons.save_lesson(
        Lesson(
            id="LES-002",
            title="Reversed research lesson",
            status=LessonStatus.DEPRECATED,
            path_globs=["app/core.py"],
            cue="cue2",
            guidance="guidance2",
            review_after_days=90,
            provenance_spec_id="SPIKE-003",
            provenance_audit_sha="a" * 64,
            applicability_condition="Under load",
        )
    )

    p1_db = p1_ctx.runtime_db
    with RuntimeStore(p1_db) as store:
        # 1 ordinary delivery run (MERGED, clean first-pass)
        store.create_run(
            RunRecord(
                id="run-deliv-1",
                spec_id="FEAT-001",
                phase=RunPhase.MERGED,
                branch_name="fc/FEAT-001",
                target_branch="main",
                coding_ms=1000,
                review_ms=500,
                verify_ms=300,
            )
        )
        # Research 1: RESEARCHING (live)
        c1 = store.claim_research_attempt(
            project_id="p1",
            spec_id="SPIKE-001",
            spec_sha="1" * 64,
            base_oid="2" * 40,
            policy_sha="a" * 64,
            backend="sandbox-local",
            budget=ResearchBudget(wall_seconds=100, trials=4),
            branch_name="fc/research-SPIKE-001",
            target_branch="main",
        )
        assert c1 is not None
        # Research 2: NEEDS_HUMAN (infra_aborted CIRCUIT_BREAKER_TRIPPED + failed step!)
        c2 = store.claim_research_attempt(
            project_id="p1",
            spec_id="SPIKE-002",
            spec_sha="1" * 64,
            base_oid="2" * 40,
            policy_sha="a" * 64,
            backend="sandbox-local",
            budget=ResearchBudget(wall_seconds=100, trials=4),
            branch_name="fc/research-SPIKE-002",
            target_branch="main",
        )
        assert c2 is not None
        r2, a2 = c2
        store.add_step(
            TimelineStep(
                id="step-res-fail",
                run_id=r2.id,
                kind=StepKind.VERIFY,
                status=StepStatus.FAILED,
                summary="Research infra fail should NOT enter delivery failure clusters",
                outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
            )
        )
        store.record_research_infra_pause(
            attempt_id=a2.attempt_id,
            epoch=a2.epoch,
            run_id=r2.id,
            spec_id="SPIKE-002",
            reason="Container crash",
            suggested_cli="forgecruise research preview SPIKE-002 --action drop",
        )
        # Research 3: RESEARCH_CLOSED after audited falsified DROP + budget overshoot
        c3 = store.claim_research_attempt(
            project_id="p1",
            spec_id="SPIKE-003",
            spec_sha="1" * 64,
            base_oid="2" * 40,
            policy_sha="a" * 64,
            backend="sandbox-local",
            budget=ResearchBudget(wall_seconds=100, trials=4),
            branch_name="fc/research-SPIKE-003",
            target_branch="main",
        )
        assert c3 is not None
        r3, a3 = c3
        store.record_research_trial(
            attempt_id=a3.attempt_id,
            project_id="p1",
            spec_id="SPIKE-003",
            run_id=r3.id,
            trial=ExperimentTrial(trial_id="t3", seq=1, state="completed", claimed_score=0.9),
            seq_hash="3" * 64,
        )
        store.record_research_budget_settlement(
            attempt_id=a3.attempt_id,
            allocation_id=f"alloc:{a3.attempt_id}",
            settlement_id="settle:overshoot",
            phase="search",
            entry_kind="settle",
            usage={"wall_seconds": 150, "trials": 1, "parallelism": 1},
        )
        store.record_research_audit_and_pause(
            attempt_id=a3.attempt_id,
            epoch=a3.epoch,
            run_id=r3.id,
            project_id="p1",
            spec_id="SPIKE-003",
            owner="alice",
            bundle_sha="4" * 64,
            audit_sha="5" * 64,
            auditor_report_sha="6" * 64,
            skeptic_report_sha="7" * 64,
            verdict_payload={
                "finding": "falsified",
                "rationale": "Replay falsified claimed win.",
                "reusable_patch": False,
                "admissible_actions": ["REWRITE", "DROP", "DEFER"],
            },
            reason="Falsified",
            suggested_cli="forgecruise research preview SPIKE-003 --action drop",
            finding="falsified",
            admissible_actions=["REWRITE", "DROP", "DEFER"],
        )
        store.commit_research_decision(
            attempt_id=a3.attempt_id,
            epoch=a3.epoch,
            expected_revision=0,
            decision_sha="9" * 64,
            action="DROP",
            target_kind=None,
            actor="alice",
            reason="Drop falsified approach",
            verdict_json='{"finding":"falsified"}',
            rendered_digests={},
            outbox_rows=[],
            project_id="p1",
            spec_id="SPIKE-003",
            run_id=r3.id,
        )
        store.finalize_terminal_research_close_in_store(
            attempt_id=a3.attempt_id,
            epoch=a3.epoch,
            run_id=r3.id,
            decision_sha="9" * 64,
            action="DROP",
            project_id="p1",
            spec_id="SPIKE-003",
            owner="alice",
            revision=1,
            actor="alice",
            reason="Closed via DROP",
        )
        # Research 4: ABORTED (cancelled)
        c4 = store.claim_research_attempt(
            project_id="p1",
            spec_id="SPIKE-004",
            spec_sha="1" * 64,
            base_oid="2" * 40,
            policy_sha="a" * 64,
            backend="sandbox-local",
            budget=ResearchBudget(wall_seconds=100, trials=4),
            branch_name="fc/research-SPIKE-004",
            target_branch="main",
        )
        assert c4 is not None
        _r4, a4 = c4
        store.cancel_research_attempt_in_store(
            attempt_id=a4.attempt_id,
            epoch=a4.epoch,
            project_id="p1",
            spec_id="SPIKE-004",
            owner="alice",
            actor="alice",
            reason="Cancelled",
        )

    # Project p2: 1 merged delivery run + 1 audited invalid research attempt + 1 confirmed attempt
    p2_ctx = _init_proj("p2")
    p2_specs = FilesystemSpecStore(p2_ctx.specs_root, repo_root=p2_ctx.control_root)
    p2_specs.save_spec(
        SpecContract(
            id="FEAT-002",
            slug="delivery-p2",
            title="Delivery feature p2",
            kind=SpecKind.FEAT,
            status=SpecStatus.MERGED,
            target_branch="main",
            owner="bob",
        )
    )
    for sid in ("SPIKE-010", "SPIKE-011"):
        p2_specs.save_spec(
            SpecContract(
                id=sid,
                slug=sid.lower(),
                title=f"Research {sid}",
                kind=SpecKind.SPIKE,
                status=SpecStatus.READY,
                target_branch="main",
                owner="bob",
                spec_review=True,
                spec_approved=True,
                research=_make_contract(f"Q for {sid}"),
            )
        )
    p2_db = p2_ctx.runtime_db
    with RuntimeStore(p2_db) as store:
        store.create_run(
            RunRecord(
                id="run-deliv-2",
                spec_id="FEAT-002",
                phase=RunPhase.MERGED,
                branch_name="fc/FEAT-002",
                target_branch="main",
                coding_ms=800,
                review_ms=400,
                verify_ms=200,
            )
        )
        c10 = store.claim_research_attempt(
            project_id="p2",
            spec_id="SPIKE-010",
            spec_sha="1" * 64,
            base_oid="2" * 40,
            policy_sha="a" * 64,
            backend="sandbox-local",
            budget=ResearchBudget(wall_seconds=100, trials=4),
            branch_name="fc/research-SPIKE-010",
            target_branch="main",
        )
        assert c10 is not None
        r10, a10 = c10
        store.record_research_audit_and_pause(
            attempt_id=a10.attempt_id,
            epoch=a10.epoch,
            run_id=r10.id,
            project_id="p2",
            spec_id="SPIKE-010",
            owner="bob",
            bundle_sha="4" * 64,
            audit_sha="5" * 64,
            auditor_report_sha="6" * 64,
            skeptic_report_sha="7" * 64,
            verdict_payload={
                "finding": "invalid",
                "rationale": "Leakage veto",
                "integrity_errors": ["Holdout leakage detected"],
            },
            reason="Invalid veto",
            suggested_cli="forgecruise research preview SPIKE-010 --action drop",
            finding="invalid",
            admissible_actions=["DROP", "DEFER"],
        )
        c11 = store.claim_research_attempt(
            project_id="p2",
            spec_id="SPIKE-011",
            spec_sha="1" * 64,
            base_oid="2" * 40,
            policy_sha="a" * 64,
            backend="sandbox-local",
            budget=ResearchBudget(wall_seconds=100, trials=4),
            branch_name="fc/research-SPIKE-011",
            target_branch="main",
        )
        assert c11 is not None
        r11, a11 = c11
        store.record_research_trial(
            attempt_id=a11.attempt_id,
            project_id="p2",
            spec_id="SPIKE-011",
            run_id=r11.id,
            trial=ExperimentTrial(trial_id="t11", seq=1, state="completed", claimed_score=0.95),
            seq_hash="e" * 64,
        )
        store.record_research_audit_and_pause(
            attempt_id=a11.attempt_id,
            epoch=a11.epoch,
            run_id=r11.id,
            project_id="p2",
            spec_id="SPIKE-011",
            owner="bob",
            bundle_sha="4" * 64,
            audit_sha="5" * 64,
            auditor_report_sha="6" * 64,
            skeptic_report_sha="7" * 64,
            verdict_payload={
                "finding": "supported",
                "rationale": "Confirmed by replay",
                "reusable_patch": True,
                "finalist_patch_sha": "f" * 64,
            },
            reason="Confirmed",
            suggested_cli="forgecruise research preview SPIKE-011 --action promote --to feat",
            finding="supported",
            admissible_actions=["PROMOTE", "REWRITE", "DROP", "DEFER"],
        )

    with TestClient(
        create_workspace_app(ws, web_dist_dir=tmp_path / "no-dist", poll_interval_sec=60.0)
    ) as client:
        # Single-project p1: ONLY 1 delivery run counted; 0 failure clusters from infra_aborted
        p1_h = client.get("/api/harness", params={"project": "p1"}).json()
        assert p1_h["telemetry"]["total_runs"] == 1
        assert p1_h["telemetry"]["merged_runs"] == 1
        assert p1_h["telemetry"]["active_runs"] == 0
        assert p1_h["telemetry"]["needs_human_runs"] == 0
        assert p1_h["telemetry"]["aborted_runs"] == 0
        assert p1_h["telemetry"]["first_pass_review_rate"] == 1.0
        assert p1_h["clusters"] == []

        p1_rp = p1_h["research_portfolio"]
        assert p1_rp["total_attempts"] == 4
        assert p1_rp["audited_decisions_count"] == 1
        assert p1_rp["claimed_wins_count"] == 1
        assert p1_rp["falsified_count"] == 1
        assert p1_rp["budget_discrepancy_count"] == 1
        assert p1_rp["active_research_lessons_count"] == 1
        assert p1_rp["research_lesson_reversal_count"] == 1
        assert "promotion_rate" not in p1_rp

        # Multi-project aggregated Harness: ONLY 2 delivery runs across p1 + p2, 0 clusters
        all_h = client.get("/api/harness").json()
        assert all_h["telemetry"]["total_runs"] == 2
        assert all_h["telemetry"]["merged_runs"] == 2
        assert all_h["telemetry"]["first_pass_review_rate"] == 1.0
        assert all_h["clusters"] == []

        all_rp = all_h["research_portfolio"]
        assert all_rp["total_attempts"] == 6
        assert all_rp["audited_decisions_count"] == 1
        assert all_rp["claimed_wins_count"] == 2
        assert all_rp["independently_confirmed_count"] == 1
        assert all_rp["invalid_veto_count"] == 1
        assert all_rp["falsified_count"] == 1
        assert all_rp["budget_discrepancy_count"] == 1
        assert all_rp["active_research_lessons_count"] == 1
        assert all_rp["research_lesson_reversal_count"] == 1


def test_research_sealed_report_loading_and_colon_prefixed_host_path_redaction(
    tmp_path: Path,
    temp_repo: Path,
) -> None:
    """Regression for r0-f1 & r0-f2: real sealed report blobs & colon-prefixed host paths."""
    import hashlib

    from fastapi.testclient import TestClient
    from forgecruise.config import ProjectConfig
    from forgecruise.models import SpecContract, SpecStatus
    from forgecruise.research.models import (
        FeasibilityTask,
        ResearchArtifact,
        ResearchArtifactBundle,
        ResearchBudget,
        ResearchContract,
        canonical_json_bytes,
    )

    repo = temp_repo
    save_config(repo, ProjectConfig(project_name="sealed-report-check"))
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)

    home_dir = "/" + "home" + "/alice/private_repo"
    colon_env = f"PYTHONPATH=/usr/local/lib:{home_dir}"
    colon_cwd = "cwd:/tmp/fc-worker-99/out/report.md"
    single_slash_file = "file:/etc/passwd"
    colon_err = "Error:/Users/bob/secret/train.py:42"
    safe_https = "https://example.com/" + "home" + "/foo"

    spec_store.save_spec(
        SpecContract(
            id="SPIKE-089",
            slug="sealed-blob-report",
            title="Real sealed bundle report check",
            kind=SpecKind.SPIKE,
            status=SpecStatus.READY,
            target_branch="main",
            owner="alice",
            spec_review=True,
            spec_approved=True,
            research=ResearchContract(
                version=1,
                question=f"Check {colon_env} and {safe_https}",
                backend="sandbox-local",
                policy_sha="a" * 64,
                budget=ResearchBudget(wall_seconds=180, trials=4),
                task=FeasibilityTask(
                    mode="C",
                    baseline_h0=f"Baseline {colon_cwd}",
                    intervention_h1=f"Intervention {single_slash_file}",
                    falsifier=f"Falsifier {colon_err}",
                    evaluation_plan_sha="b" * 64,
                ),
            ),
        )
    )

    db_path = repo / ".forgecruise" / "state" / "runtime.db"
    state_dir = repo / ".forgecruise" / "state"
    with RuntimeStore(db_path) as store:
        store.sync_specs(spec_store.list_specs(include_archived=True))
        claimed = store.claim_research_attempt(
            project_id="sealed-report-check",
            spec_id="SPIKE-089",
            spec_sha=compute_spec_sha(spec_store.get_spec("SPIKE-089")),
            base_oid="2" * 40,
            policy_sha="a" * 64,
            backend="sandbox-local",
            budget=ResearchBudget(wall_seconds=180, trials=4),
            branch_name="fc/research-SPIKE-089",
            target_branch="main",
        )
        assert claimed is not None
        run, att = claimed

        # Write a real production-layout sealed bundle under research/adapters/sealed/<attempt_id>
        # with ResearchArtifactBundle (`files` is a JSON list, top-level `report_sha`) and ZERO
        # inline `verdict_meta["report_excerpt"]`.
        report_md = (
            f"# Sealed Production Report\n\n"
            f"Observed {colon_env}, {colon_cwd}, {single_slash_file}, {colon_err}.\n"
            f"Reference URL: {safe_https}\n"
        )
        report_bytes = report_md.encode("utf-8")
        report_sha = hashlib.sha256(report_bytes).hexdigest()
        sealed_dir = state_dir / "research" / "adapters" / "sealed" / att.attempt_id
        blobs_dir = sealed_dir / "blobs"
        blobs_dir.mkdir(parents=True, exist_ok=True)
        (blobs_dir / report_sha).write_bytes(report_bytes)

        bundle = ResearchArtifactBundle(
            request_sha="3" * 64,
            journal_sha="4" * 64,
            final_seq=1,
            files=(
                ResearchArtifact(
                    path="report.md",
                    sha256=report_sha,
                    size_bytes=len(report_bytes),
                    media_type="text/markdown",
                    role="report",
                ),
            ),
            trials=(),
            report_sha=report_sha,
        )
        (sealed_dir / "sealed_bundle.json").write_bytes(canonical_json_bytes(bundle))

        # Pause at Gate #5 WITHOUT inline report_excerpt and WITHOUT any outbox experiment_report
        store.record_research_audit_and_pause(
            attempt_id=att.attempt_id,
            epoch=att.epoch,
            run_id=run.id,
            project_id="sealed-report-check",
            spec_id="SPIKE-089",
            owner="alice",
            bundle_sha="5" * 64,
            audit_sha="6" * 64,
            auditor_report_sha="7" * 64,
            skeptic_report_sha="8" * 64,
            verdict_payload={
                "finding": "supported",
                "rationale": f"Audit note {colon_err}",
                "reusable_patch": True,
                "admissible_actions": ["PROMOTE", "REWRITE", "DROP", "DEFER"],
                "evidence_audit_complete": True,
            },
            reason=f"Ready ({colon_cwd})",
            suggested_cli="forgecruise research preview SPIKE-089 --action promote --to feat",
            finding="supported",
            admissible_actions=["PROMOTE", "REWRITE", "DROP", "DEFER"],
        )
        store.append_event(
            "research.trial_recorded",
            f"Worker trace {colon_env} {single_slash_file} {colon_err}",
            spec_id="SPIKE-089",
            run_id=run.id,
            payload={"owner": "alice", "cwd": colon_cwd, "url": safe_https},
        )

    leaked_tokens = [
        "/usr/local/lib",
        home_dir,
        "/tmp/fc-worker-99",
        "/etc/passwd",
        "/Users/bob/secret/train.py",
    ]

    with TestClient(
        create_app(repo, web_dist_dir=tmp_path / "no-dist", poll_interval_sec=60.0)
    ) as client:
        # 1. Detail endpoint loads the real sealed report blob and redacts all colon-prefixed paths
        detail_resp = client.get("/api/specs/SPIKE-089/research")
        assert detail_resp.status_code == 200
        for tok in leaked_tokens:
            assert tok not in detail_resp.text, f"Unredacted host path {tok!r} in research detail"
        detail = detail_resp.json()
        assert "# Sealed Production Report" in detail["report_excerpt"]
        assert safe_https in detail["report_excerpt"]
        assert safe_https in detail["contract_summary"]["question"]

        # An in-state symlink must not redirect the sealed report read.
        moved_blobs = blobs_dir.rename(state_dir / "other-blobs")
        blobs_dir.symlink_to(moved_blobs, target_is_directory=True)
        fallback = client.get("/api/specs/SPIKE-089/research").json()["report_excerpt"]
        assert "Audit note" in fallback
        assert "Sealed Production Report" not in fallback

        # 2. List endpoint also redacts colon-prefixed host paths while keeping safe HTTPS URL
        list_resp = client.get("/api/specs")
        assert list_resp.status_code == 200
        for tok in leaked_tokens:
            assert tok not in list_resp.text, f"Unredacted host path {tok!r} in /api/specs"
        assert safe_https in list_resp.text

        # 3. SSE stream redacts colon-prefixed paths while keeping safe HTTPS URL
        sse_chunks: list[str] = []
        with client.stream("GET", "/api/events", params={"since_id": 0, "max_events": 3}) as stream:
            assert stream.status_code == 200
            for chunk in stream.iter_text():
                sse_chunks.append(chunk)
        sse_text = "".join(sse_chunks)
        for tok in leaked_tokens:
            assert tok not in sse_text, f"Unredacted host path {tok!r} in SSE stream"
        assert safe_https in sse_text


def test_research_report_rejects_relative_and_parent_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forgecruise.projections import _read_regular_file_safe_bounded

    monkeypatch.chdir(tmp_path)
    report = tmp_path / "report.md"
    report.write_text("report", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    assert _read_regular_file_safe_bounded(report, allowed_root=tmp_path) == "report"
    assert _read_regular_file_safe_bounded(Path("report.md"), allowed_root=tmp_path) is None
    traversal = tmp_path / "docs" / ".." / "report.md"
    assert _read_regular_file_safe_bounded(traversal, allowed_root=tmp_path) is None


def test_research_infra_pause_sse_redacts_paths_and_bounds_payload(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    import json

    from fastapi.testclient import TestClient
    from forgecruise.projections import MAX_RESEARCH_SSE_STRING_CHARS

    exchange = temp_repo / ".forgecruise/state/research/exchanges/private-exchange"
    runtime_store.append_event(
        "run.needs_human",
        f"Exchange failed: {exchange}",
        spec_id="SPIKE-090",
        payload={
            "gate": "circuit_breaker_tripped",
            "attempt_id": "attempt-090",
            "outcome": "infra_aborted",
            "suggested_cli": f"inspect {exchange} " + "x" * 2000,
        },
    )
    with TestClient(create_app(temp_repo, store=runtime_store)) as client:
        response = client.get("/api/events", params={"since_id": 0, "max_events": 1})
    assert "event: run.needs_human" in response.text
    assert "private-exchange" not in response.text
    event = json.loads(response.text.split("data: ", 1)[1])
    assert event["message"] == "Exchange failed: [REDACTED_PATH]"
    assert event["payload"]["attempt_id"] == "attempt-090"
    cli = event["payload"]["suggested_cli"]
    assert cli.startswith("inspect [REDACTED_PATH]")
    assert len(cli) <= MAX_RESEARCH_SSE_STRING_CHARS


def _claim_api_research_run(
    store: RuntimeStore, sid: str
) -> tuple[RunRecord, ResearchAttemptRecord]:
    from forgecruise.research.models import ResearchBudget

    claimed = store.claim_research_attempt(
        project_id="demo-app",
        spec_id=sid,
        spec_sha="a" * 64,
        base_oid="b" * 40,
        policy_sha="c" * 64,
        backend="sandbox",
        budget=ResearchBudget(wall_seconds=60),
        branch_name=f"fc/{sid}",
        target_branch="main",
    )
    assert claimed is not None
    return claimed


def test_research_reason_redaction_in_store_and_legacy_generic_runs(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from fastapi.testclient import TestClient

    secret = "ghp_" + "OldRunSecretSentinel123456"
    reason = f"Exchange: /var/tmp/private-bundle {secret} file:///srv/secret-run"
    for sid in ("SPIKE-101", "SPIKE-102"):
        run, attempt = _claim_api_research_run(runtime_store, sid)
        if sid == "SPIKE-101":
            result = runtime_store.abort_absent_research_attempt(
                attempt, reason=reason, release=lambda: None
            )
            assert result is not None
        else:
            paused = runtime_store.record_research_infra_pause(
                attempt_id=attempt.attempt_id,
                epoch=attempt.epoch,
                run_id=run.id,
                spec_id=sid,
                reason=reason,
                suggested_cli="",
            )
            assert paused is not None
        saved = runtime_store.get_run(run.id)
        assert saved is not None
        assert saved.status_reason == "Exchange: [REDACTED_PATH] [REDACTED] [REDACTED_PATH]"
        # Older DBs have unredacted values persisted across both terminal and paused runs.
        runtime_store.update_run(saved.model_copy(update={"status_reason": reason}))

    with TestClient(create_app(temp_repo, store=runtime_store)) as client:
        runs = client.get("/api/runs").json()
        assert len(runs) == 2
        for item in runs:
            assert item["status_reason"] == "Exchange: [REDACTED_PATH] [REDACTED] [REDACTED_PATH]"
            assert (
                client.get(f"/api/runs/{item['id']}").json()["status_reason"]
                == item["status_reason"]
            )


def test_research_contract_key_redaction(temp_repo: Path, runtime_store: RuntimeStore) -> None:
    from fastapi.testclient import TestClient
    from forgecruise.models import SpecContract
    from forgecruise.research.models import OptimizationTask, ResearchBudget, ResearchContract

    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec_store.save_spec(
        SpecContract(
            id="SPIKE-103",
            kind=SpecKind.SPIKE,
            slug="key-redaction",
            title="Redaction",
            spec_review=True,
            research=ResearchContract(
                question="What is the minimum?",
                backend="ghp_" + "ContractSecret123456",
                policy_sha="a" * 64,
                budget=ResearchBudget(wall_seconds=60),
                task=OptimizationTask(
                    metric_name="file:///private/metric",
                    direction="minimize",
                    unit="ms",
                    min_effect=1.0,
                    evaluation_plan_sha="b" * 64,
                ),
            ),
        )
    )
    with TestClient(create_app(temp_repo, store=runtime_store)) as client:
        for view in (client.get("/api/specs").json()[0], client.get("/api/specs/SPIKE-103").json()):
            assert view["research"]["backend"] == "REDACTED"
            assert view["research"]["task"]["metric_name"] == "REDACTED"


def test_research_projection_chunking(temp_repo: Path, runtime_store: RuntimeStore) -> None:
    import sqlite3

    from forgecruise.config import resolve_workspace
    from forgecruise.models import SpecContract
    from forgecruise.projections import build_spec_views, load_project_harness_data
    from forgecruise.store import BULK_QUERY_CHUNK_SIZE

    specs = []
    for i in range(BULK_QUERY_CHUNK_SIZE + 1):
        sid = f"SPIKE-{i + 1:03d}"
        specs.append(
            SpecContract(id=sid, slug=f"attempt-{i}", kind=SpecKind.SPIKE, title=sid, owner="alice")
        )
        _claim_api_research_run(runtime_store, sid)

    runtime_store._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, BULK_QUERY_CHUNK_SIZE)
    views = build_spec_views(runtime_store, specs)
    assert len(views) == len(specs)
    assert all(view.research_summary is not None for view in views)
    data = load_project_harness_data(
        resolve_workspace(temp_repo), store=runtime_store, specs=specs, owner="alice"
    )
    assert data.runtime_status == "ok"
    assert len(data.research_run_keys) >= len(specs)
    assert not data.runs


def test_les_001_all_registered_routes_strictly_readonly_and_sqlite_zero_write(
    tmp_path: Path,
) -> None:
    """LES-001: inspect ALL registered FastAPI routes across factories/SPA + SQLite zero-write."""
    import sqlite3

    from fastapi.testclient import TestClient
    from forgecruise.config import project_config_path
    from forgecruise.models import SpecContract
    from forgecruise.research.models import OptimizationTask, ResearchBudget, ResearchContract
    from starlette.routing import BaseRoute, Mount, Route, WebSocketRoute
    from starlette.staticfiles import StaticFiles

    # 1. Build single-repo workspace and multi-project workspace (each with a research attempt).
    single_repo = create_demo_workspace(tmp_path / "single")
    single_specs = FilesystemSpecStore(
        specs_root_path(single_repo, load_config(single_repo)), repo_root=single_repo
    )
    research_spec = SpecContract(
        id="SPIKE-077",
        kind=SpecKind.SPIKE,
        slug="les-001-readonly-check",
        title="Read-only research endpoint check",
        spec_review=True,
        research=ResearchContract(
            question="Verify read-only research route?",
            backend="sandbox",
            policy_sha="a" * 64,
            budget=ResearchBudget(wall_seconds=60),
            task=OptimizationTask(
                metric_name="latency_ms",
                direction="minimize",
                unit="ms",
                min_effect=1.0,
                evaluation_plan_sha="b" * 64,
            ),
        ),
    )
    single_specs.save_spec(research_spec)
    with RuntimeStore(runtime_db_path(single_repo)) as rw_single:
        _claim_api_research_run(rw_single, "SPIKE-077")
        rw_single.append_event("run.updated", "les-001 probe", spec_id="SPIKE-077")

    ws_root = tmp_path / "workspace"
    save_workspace_config(ws_root, WorkspaceConfig(projects_dir="projects"))
    proj_dir = ws_root / "projects" / "alpha"
    proj_dir.mkdir(parents=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "alpha",
                "repo_path": str(single_repo),
                "default_branch": "main",
            }
        ),
        encoding="utf-8",
    )
    alpha_ctx = load_workspace_project_context(ws_root, "alpha", env={})
    alpha_specs = FilesystemSpecStore(alpha_ctx.specs_root, repo_root=alpha_ctx.control_root)
    alpha_specs.save_spec(research_spec)
    with RuntimeStore(alpha_ctx.runtime_db) as rw_alpha:
        _claim_api_research_run(rw_alpha, "SPIKE-077")
        rw_alpha.append_event("run.updated", "les-001 probe", spec_id="SPIKE-077")

    # 2. Build static SPA directory with assets/ and index.html.
    spa_dist = tmp_path / "spa-dist"
    (spa_dist / "assets").mkdir(parents=True)
    (spa_dist / "index.html").write_text("<!doctype html><title>FC</title>", encoding="utf-8")
    (spa_dist / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")
    no_dist = tmp_path / "no-dist"

    expected_api_paths = {
        "/api/health",
        "/api/projects",
        "/api/overview",
        "/api/specs",
        "/api/specs/{spec_id}",
        "/api/specs/{spec_id}/research",
        "/api/runs",
        "/api/runs/{run_id}",
        "/api/harness",
        "/api/events",
    }
    allowed_methods = {"GET", "HEAD"}

    def _collect_and_verify_routes(routes: list[BaseRoute], *, has_spa: bool) -> set[str]:
        seen_paths: set[str] = set()
        saw_assets_mount = False
        for route in routes:
            assert not isinstance(route, WebSocketRoute), f"Unexpected websocket route: {route!r}"
            if isinstance(route, Mount):
                assert has_spa, f"Unexpected Mount without SPA: {route.path!r}"
                assert route.path == "/assets", f"Unexpected Mount path: {route.path!r}"
                assert isinstance(route.app, StaticFiles), (
                    f"Mount {route.path!r} must be read-only StaticFiles, got {type(route.app)}"
                )
                saw_assets_mount = True
                if getattr(route, "routes", None):
                    seen_paths.update(_collect_and_verify_routes(list(route.routes), has_spa=True))
                continue
            assert isinstance(route, Route), f"Unexpected route type: {type(route)}"
            methods = set(route.methods or set())
            assert methods, f"Route {route.path!r} has empty methods"
            assert methods <= allowed_methods, (
                f"Route {route.path!r} registered non-read-only methods: "
                f"{sorted(methods - allowed_methods)}"
            )
            seen_paths.add(route.path)
        if has_spa:
            assert saw_assets_mount, "Expected /assets StaticFiles mount when SPA is enabled"
        return seen_paths

    # 3. Inspect ALL registered routes across create_app & create_workspace_app x (no SPA, SPA).
    matrix = [
        ("single_no_spa", create_app(single_repo, web_dist_dir=no_dist), False),
        ("single_spa", create_app(single_repo, web_dist_dir=spa_dist), True),
        ("ws_no_spa", create_workspace_app(ws_root, web_dist_dir=no_dist), False),
        ("ws_spa", create_workspace_app(ws_root, web_dist_dir=spa_dist), True),
    ]
    for label, app, has_spa in matrix:
        registered_paths = _collect_and_verify_routes(list(app.routes), has_spa=has_spa)
        assert expected_api_paths <= registered_paths, (
            f"{label}: missing API paths {sorted(expected_api_paths - registered_paths)}"
        )
        if has_spa:
            assert {"/", "/{spa_path:path}"} <= registered_paths, label
        else:
            assert {"/api", "/api/"} <= registered_paths, label

        schema_paths = app.openapi().get("paths", {})
        assert expected_api_paths <= set(schema_paths), label
        for route_path, methods_map in schema_paths.items():
            assert {m.lower() for m in methods_map} == {"get"}, (label, route_path)

        with TestClient(app) as client:
            for probe in (
                "/api/specs",
                "/api/specs/SPIKE-077/research",
                "/api/events",
                "/api",
                "/api/",
            ):
                for verb in ("post", "put", "patch", "delete"):
                    resp = getattr(client, verb)(probe)
                    assert resp.status_code == 405, (label, verb, probe, resp.status_code)
            if has_spa:
                assert client.get("/assets/app.js").status_code == 200
                for verb in ("post", "put", "patch", "delete"):
                    resp = getattr(client, verb)("/assets/app.js")
                    assert resp.status_code == 405, (
                        label,
                        verb,
                        "/assets/app.js",
                        resp.status_code,
                    )

    # 4. Pair route inspection with strict mode=ro SQLite authorizer zero-write trace.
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

    for label, db_path, build_fn in (
        (
            "single",
            runtime_db_path(single_repo),
            lambda ro: create_app(single_repo, store=ro, web_dist_dir=no_dist),
        ),
        (
            "workspace",
            alpha_ctx.runtime_db,
            lambda ro: create_workspace_app(ws_root, stores={"alpha": ro}, web_dist_dir=no_dist),
        ),
    ):
        ro_store = RuntimeStore(db_path, read_only=True)
        write_attempts: list[tuple[int, str | None, str | None]] = []
        traced_sql: list[str] = []

        def _authorizer(
            action: int,
            arg1: str | None,
            arg2: str | None,
            _db: str | None,
            _trigger: str | None,
            *,
            _writes: list[tuple[int, str | None, str | None]] = write_attempts,
        ) -> int:
            if action in disallowed_actions:
                _writes.append((action, arg1, arg2))
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_PRAGMA and arg1 and arg2 is not None:
                _writes.append((action, arg1, arg2))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        ro_store._conn.set_authorizer(_authorizer)  # noqa: SLF001
        ro_store._conn.set_trace_callback(traced_sql.append)  # noqa: SLF001
        try:
            with TestClient(build_fn(ro_store)) as client:
                assert client.get("/api/health").status_code == 200
                assert client.get("/api/projects").status_code == 200
                assert client.get("/api/overview").status_code == 200
                assert client.get("/api/specs").status_code == 200
                assert client.get("/api/specs/SPIKE-077").status_code == 200
                assert client.get("/api/specs/SPIKE-077/research").status_code == 200
                runs = client.get("/api/runs").json()
                assert runs, label
                assert client.get(f"/api/runs/{runs[0]['id']}").status_code == 200
                assert client.get("/api/harness").status_code == 200
                assert (
                    client.get("/api/events", params={"since_id": 0, "max_events": 1}).status_code
                    == 200
                )
                assert client.get("/api").status_code == 404
                assert client.get("/api/").status_code == 404
        finally:
            ro_store._conn.set_authorizer(None)  # noqa: SLF001
            ro_store._conn.set_trace_callback(None)  # noqa: SLF001
            ro_store.close()

        assert write_attempts == [], f"{label}: unexpected SQLite write attempts: {write_attempts}"
        assert traced_sql, f"{label}: expected read SQL queries to execute"
