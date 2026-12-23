"""Integration tests for read-only `GET /api/architecture` and `forgecruise harness arch` CLI."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import httpx
from forgecruise.api.app import create_app
from forgecruise.cli.main import app as cli_app
from forgecruise.config import ProjectConfig, runtime_db_path, save_config, specs_root_path
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from typer.testing import CliRunner


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _create_sample_project(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Arch Tester")
    _git(repo, "config", "user.email", "arch@example.com")

    (repo / "app").mkdir()
    (repo / "app" / "__init__.py").write_text('"""Application package."""\n', encoding="utf-8")
    (repo / "app" / "models.py").write_text(
        '"""Domain models."""\nclass Item:\n    pass\n',
        encoding="utf-8",
    )
    (repo / "app" / "service.py").write_text(
        '"""Business service."""\nfrom app.models import Item\n\ndef fetch() -> Item:\n'
        "    return Item()\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: initial app")

    cfg = ProjectConfig(project_name="arch-sample", default_branch="main")
    save_config(repo, cfg)
    FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo).ensure_dirs()


def test_get_architecture_endpoint_and_cli_harness_arch(tmp_path: Path) -> None:
    """Verify read-only `GET /api/architecture` and `forgecruise harness arch [--json]`."""
    repo = tmp_path / "arch-sample"
    _create_sample_project(repo)

    with RuntimeStore(runtime_db_path(repo)) as store:
        fastapi_app = create_app(repo, store=store, web_dist_dir=repo / "no-dist")

        # Confirm strictly read-only HTTP methods on /api/architecture
        schema = fastapi_app.openapi()
        arch_ops = schema["paths"]["/api/architecture"]
        assert set(arch_ops.keys()) == {"get"}
        assert arch_ops["get"]["operationId"] == "getArchitecture"

        async def _call_api() -> None:
            transport = httpx.ASGITransport(app=fastapi_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get("/api/architecture")
                assert resp.status_code == 200
                data = resp.json()
                assert data["project_id"] == "arch-sample"
                assert data["total_modules"] == 3
                assert data["violation_count"] == 0
                assert data["head_sha"]
                mod_ids = {m["module_id"] for m in data["modules"]}
                assert {"app", "app.models", "app.service"} <= mod_ids
                models_node = next(m for m in data["modules"] if m["module_id"] == "app.models")
                assert "app.service" in models_node["imported_by"]

                # Second call hits HEAD-keyed cache cleanly
                resp2 = await client.get("/api/architecture")
                assert resp2.status_code == 200
                assert resp2.json()["generated_at"] == data["generated_at"]

                # Unknown project filter returns 404
                missing = await client.get("/api/architecture?project=unknown-proj")
                assert missing.status_code == 404

        asyncio.run(_call_api())

    runner = CliRunner()
    json_res = runner.invoke(cli_app, ["harness", "arch", "--path", str(repo), "--json"])
    assert json_res.exit_code == 0, json_res.stdout
    payload = json.loads(json_res.stdout)
    assert payload["total_modules"] == 3
    assert payload["violation_count"] == 0

    rich_res = runner.invoke(cli_app, ["harness", "arch", "--path", str(repo)])
    assert rich_res.exit_code == 0, rich_res.stdout
    assert "Architecture Map (arch-sample)" in rich_res.stdout
    assert "Violations: 0" in rich_res.stdout


def test_demo_workspace_populates_evidence_brief_structural_diff_and_architecture(
    tmp_path: Path,
) -> None:
    """Verify `--demo-workspace` surfaces EvidenceBrief, downgraded risk audit, and Arch Map."""
    from forgecruise.api.app import create_demo_workspace

    demo_repo = create_demo_workspace(tmp_path)
    with RuntimeStore(runtime_db_path(demo_repo)) as store:
        fastapi_app = create_app(demo_repo, store=store, web_dist_dir=demo_repo / "no-dist")

        async def _verify_demo() -> None:
            transport = httpx.ASGITransport(app=fastapi_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                arch = (await client.get("/api/architecture")).json()
                assert arch["total_modules"] >= 5
                assert arch["violation_count"] == 0
                queries_node = next(m for m in arch["modules"] if m["module_id"] == "app.queries")
                assert "app.service" in queries_node["imported_by"]

                runs = (await client.get("/api/runs")).json()
                pr_gate_run = next(
                    r for r in runs if r["needs_human_gate"] == "awaiting_pr_approval"
                )
                detail = (await client.get(f"/api/runs/{pr_gate_run['id']}")).json()
                assert detail["evidence_brief"] is not None
                assert detail["evidence_brief"]["downgraded_blocking_count"] >= 1
                assert any(
                    item["kind"] == "downgraded_blocker"
                    for item in detail["evidence_brief"]["risk_audit_items"]
                )
                assert detail["structural_diff"] is not None
                blast = detail["structural_diff"]["blast_radius"]
                assert "app.queries" in blast["direct_modules"]
                assert "app.service" in blast["impacted_depth_1"]
                assert "app.api_handler" in blast["impacted_depth_2"]
                assert blast["public_signature_changes"] >= 1

        asyncio.run(_verify_demo())
