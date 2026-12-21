"""Unit and API tests for tools/web_preview.py."""

from __future__ import annotations

import socket
from pathlib import Path
from runpy import run_path

import pytest
from fastapi.testclient import TestClient

from forgecruise.api.app import create_app
from forgecruise.models import ExceptionRootCause, RunState
from forgecruise.runtime import build_local_engine

ROOT = Path(__file__).resolve().parents[1]
PREVIEW = run_path(str(ROOT / "tools/web_preview.py"))


def test_seed_demo_data_populates_all_three_views_and_serves_api(tmp_path):
    engine = build_local_engine(tmp_path, initialize=True)
    try:
        creds = PREVIEW["seed_demo_data"](
            engine,
            repo_path=str(tmp_path),
            admin_token="preview-admin-token",
            engineer_token="preview-engineer-token",
        )
        assert creds.seeded is True
        assert creds.admin_id == "bob"
        assert creds.engineer_id == "alice"

        plans = {p.plan_id: p for p in engine.repo.list_plans("demo")}
        assert {"cache-policy", "auth-audit", "delivery-demo", "budget-demo"} <= set(plans)
        assert len(engine.repo.list_comments("cache-policy")) == 1
        assert len(engine.repo.list_revisions("auth-audit")) == 1

        runs = engine.repo.list_runs("demo")
        states = {r.state for r in runs}
        assert RunState.READY in states
        assert RunState.BLOCKED in states

        bundles = engine.repo.list_bundles()
        assert len(bundles) >= 2

        exceptions = engine.repo.list_exceptions("demo")
        assert any(e.root_cause == ExceptionRootCause.BUDGET_EXHAUSTED for e in exceptions)

        client = TestClient(create_app(engine))
        assert client.get("/healthz").status_code == 200
        assert client.get("/v1/me").status_code == 401

        bob_headers = {"Authorization": f"Bearer {creds.admin_token}"}
        alice_headers = {"Authorization": f"Bearer {creds.engineer_token}"}
        assert client.get("/v1/me", headers=bob_headers).json()["actor_id"] == "bob"
        assert client.get("/v1/me", headers=alice_headers).json()["actor_id"] == "alice"
        assert len(client.get("/v1/plans", headers=bob_headers).json()) == 4
        assert len(client.get("/v1/runs", headers=bob_headers).json()) == 2
        assert len(client.get("/v1/bundles", headers=bob_headers).json()) >= 2
        assert len(client.get("/v1/exceptions", headers=bob_headers).json()) >= 1
    finally:
        engine.repo.close()


def test_seed_empty_leaves_project_without_demo_plans(tmp_path):
    engine = build_local_engine(tmp_path, initialize=True)
    try:
        creds = PREVIEW["seed_demo_data"](engine, repo_path=str(tmp_path), seed="empty")
        assert creds.seeded is False
        assert engine.repo.list_plans("demo") == []
        assert engine.repo.list_runs("demo") == []
    finally:
        engine.repo.close()


def test_validate_options_enforces_boundaries(tmp_path):
    validate = PREVIEW["validate_options"]

    with pytest.raises(ValueError, match="differ"):
        validate(
            mode="dev",
            seed="demo",
            state_dir=None,
            port=8787,
            api_port=8787,
            repo_root=ROOT,
        )

    with pytest.raises(ValueError, match="outside the repository"):
        validate(
            mode="build",
            seed="demo",
            state_dir=ROOT / "web",
            port=8787,
            api_port=8787,
            repo_root=ROOT,
        )

    with pytest.raises(ValueError, match="No initialized"):
        validate(
            mode="build",
            seed="demo",
            state_dir=tmp_path,
            port=8787,
            api_port=8787,
            repo_root=ROOT,
        )

    (tmp_path / "config.json").write_text('{"project_id": "demo"}\n', encoding="utf8")
    resolved = validate(
        mode="dev",
        seed="demo",
        state_dir=tmp_path,
        port=5173,
        api_port=8787,
        repo_root=ROOT,
    )
    assert resolved == tmp_path.resolve()


def test_check_port_available_detects_bound_loopback_port():
    check_port = PREVIEW["check_port_available"]
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as bound:
        bound.bind(("127.0.0.1", 0))
        bound.listen(1)
        busy_port = bound.getsockname()[1]
        with pytest.raises(RuntimeError, match="already in use"):
            check_port(busy_port)


def test_parse_node_major():
    parse = PREVIEW["parse_node_major"]
    assert parse("22.14.0\n") == 22
    assert parse("v20.19.1") == 20
    with pytest.raises(RuntimeError, match="Unexpected Node.js"):
        parse("unknown")


def test_should_use_watch_polling_honors_flag_and_env(monkeypatch):
    poll = PREVIEW["should_use_watch_polling"]
    assert poll(force_poll=True) is True
    monkeypatch.setenv("FORGECRUISE_WATCH_POLLING", "1")
    assert poll(force_poll=False) is True
