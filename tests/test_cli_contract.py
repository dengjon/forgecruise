"""CLI contract tests: --json output, deterministic exit codes, and end-to-end local flow."""

from __future__ import annotations

import json
from pathlib import Path

from forgecruise.cli import main


def _run_cli(capsys, argv: list[str]) -> tuple[int, dict]:
    import forgecruise.cli as cli

    cli.test_actor = argv[argv.index("--actor") + 1] if "--actor" in argv else "eng-a"
    code = main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


def test_cli_full_local_lifecycle_and_exit_codes(
    tmp_path: Path, capsys, monkeypatch, request
) -> None:
    state_dir = str(tmp_path / "state")
    repo_dir = str(tmp_path / "repo")
    Path(repo_dir).mkdir()

    # 1. doctor --json
    code, doc = _run_cli(capsys, ["doctor", "--state-dir", state_dir, "--json"])
    assert code == 0
    assert doc["healthy"] is True

    # 2. init --json
    code, init_data = _run_cli(
        capsys,
        [
            "init",
            "--state-dir",
            state_dir,
            "--repo-path",
            repo_dir,
            "--adapter",
            "simulation",
            "--admin",
            "eng-a",
            "--project-id",
            "demo",
            "--json",
        ],
    )
    assert code == 0
    assert init_data["initialized"] is True
    assert init_data["project_id"] == "demo"

    from fastapi.testclient import TestClient

    from forgecruise.api.app import create_app
    from forgecruise.api.auth import enroll
    from forgecruise.runtime import build_local_engine

    engine = build_local_engine(state_dir)
    request.addfinalizer(engine.repo.close)
    tokens = {
        "eng-a": (Path(state_dir) / "admin.token").read_text().strip(),
        "eng-b": enroll(engine, "eng-b", "eng-b", "engineer"),
    }
    app = create_app(engine)
    import forgecruise.cli as cli

    def connect(state):
        return TestClient(app, headers={"Authorization": "Bearer " + tokens[cli.test_actor]})

    monkeypatch.setattr(cli, "_connect", connect)
    # 3. sim --seed 42 --iterations 25 --json
    code, sim_data = _run_cli(capsys, ["sim", "--seed", "42", "--iterations", "25", "--json"])
    assert code == 0
    assert sim_data["passed"] is True
    assert sim_data["scenarios_run"] == 25

    # 4. sim replay --seed 42 --json
    code, rep_data = _run_cli(capsys, ["sim", "replay", "--seed", "42", "--json"])
    assert code == 0
    assert rep_data["passed"] is True
    assert rep_data["scenarios_run"] == 1

    # 5. plan new -> export -> review comment -> resolve -> freeze
    export_yaml = str(tmp_path / "repo" / ".forgecruise" / "plans" / "p1.yaml")
    code, plan_data = _run_cli(
        capsys,
        [
            "plan",
            "new",
            "p1",
            "--title",
            "CLI Smoke Plan",
            "--export-path",
            export_yaml,
            "--state-dir",
            state_dir,
            "--actor",
            "eng-a",
            "--json",
        ],
    )
    assert code == 0
    assert Path(export_yaml).exists()

    code, cmt = _run_cli(
        capsys,
        [
            "review",
            "comment",
            "p1",
            "--clause",
            "C1",
            "--body",
            "Clarify edge case",
            "--blocking",
            "--state-dir",
            state_dir,
            "--actor",
            "eng-b",
            "--json",
        ],
    )
    assert code == 0

    code, rev = _run_cli(
        capsys,
        ["plan", "freeze", "p1", "--state-dir", state_dir, "--actor", "eng-a", "--json"],
    )
    assert code == 0
    rev_id = rev["revision_id"]

    # Blocking comment -> approve fails with exit code 2 (validation)
    code, err = _run_cli(
        capsys,
        ["approve", rev_id, "--state-dir", state_dir, "--actor", "eng-b", "--json"],
    )
    assert code == 2
    assert err["exit_code"] == 2

    # Resolve comment
    code, _ = _run_cli(
        capsys,
        [
            "review",
            "resolve-comment",
            cmt["comment_id"],
            "--state-dir",
            state_dir,
            "--actor",
            "eng-b",
            "--json",
        ],
    )
    assert code == 0

    # Team self-approval -> exit code 4 (forbidden)
    code, err4 = _run_cli(
        capsys,
        ["approve", rev_id, "--state-dir", state_dir, "--actor", "eng-a", "--json"],
    )
    assert code == 4
    assert err4["error"] == "self_approval_forbidden"

    # Peer approval -> exit code 0
    code, approved = _run_cli(
        capsys,
        ["approve", rev_id, "--state-dir", state_dir, "--actor", "eng-b", "--json"],
    )
    assert code == 0
    run_id = approved["run"]["run_id"]

    # Drive run -> Ready
    code, driven = _run_cli(capsys, ["run", "drive", run_id, "--state-dir", state_dir, "--json"])
    assert code == 0
    assert driven["state"] == "Ready"
    bundle_id = driven["active_bundle_id"]

    # Fetch bundle digest via run show
    code, run_show = _run_cli(capsys, ["run", "show", run_id, "--state-dir", state_dir, "--json"])
    assert code == 0
    bundle_digest = run_show["bundles"][-1]["bundle_digest"]

    # Return bundle by clause -> Repair -> re-drive -> Accept -> Merged
    code, ret_data = _run_cli(
        capsys,
        [
            "return",
            bundle_id,
            "--digest",
            bundle_digest,
            "--clause",
            "C1",
            "--actual",
            "missing retry",
            "--expected",
            "retry once",
            "--reason",
            "Need retry fallback",
            "--state-dir",
            state_dir,
            "--actor",
            "eng-b",
            "--json",
        ],
    )
    assert code == 0
    assert ret_data["run"]["state"] == "Repair"

    code, driven2 = _run_cli(capsys, ["run", "drive", run_id, "--state-dir", state_dir, "--json"])
    assert code == 0 and driven2["state"] == "Ready"
    bundle_id2 = driven2["active_bundle_id"]

    code, run_show2 = _run_cli(capsys, ["run", "show", run_id, "--state-dir", state_dir, "--json"])
    bundle_digest2 = run_show2["bundles"][-1]["bundle_digest"]

    # Wrong digest -> exit code 3 (optimistic lock conflict)
    code, err3 = _run_cli(
        capsys,
        [
            "accept",
            bundle_id2,
            "--digest",
            "sha256:wrong",
            "--state-dir",
            state_dir,
            "--actor",
            "eng-b",
            "--json",
        ],
    )
    assert code == 3

    # Correct digest -> Merged
    code, acc = _run_cli(
        capsys,
        [
            "accept",
            bundle_id2,
            "--digest",
            bundle_digest2,
            "--state-dir",
            state_dir,
            "--actor",
            "eng-b",
            "--json",
        ],
    )
    assert code == 0
    assert acc["run"]["state"] == "Merged"

    # Status & harness metrics
    code, status_data = _run_cli(capsys, ["status", "--state-dir", state_dir, "--json"])
    assert code == 0 and status_data["run_count"] == 1

    code, metrics = _run_cli(capsys, ["harness", "metrics", "--state-dir", state_dir, "--json"])
    assert code == 0 and metrics["sample_size"] == 1


def test_legacy_instance_retains_database_and_plan_directory(tmp_path, monkeypatch):
    import pytest

    from forgecruise.errors import InfraError
    from forgecruise.models import Actor, Clause, PlanDraft
    from forgecruise.runtime import (
        build_local_engine,
        database_path,
        resolve_state_dir,
        save_local_config,
    )

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setenv("FORGECRUISE_STATE_DIR", str(state))
    assert resolve_state_dir() == state
    engine = build_local_engine(state, initialize=True)
    project = engine.create_project(project_id="p", name="Project", repo_path=str(tmp_path))
    assert project.sync_dir == ".forgecruise/plans"
    engine.repo.save_project(project.model_copy(update={"sync_dir": ".planferry/plans"}))
    engine.repo.close()
    save_local_config(state, {"adapter": "simulation", "project_id": "p"})
    (state / "forgecruise.db").rename(state / "planferry.db")

    engine = build_local_engine(state)
    try:
        actor = Actor(actor_id="alice")
        draft = PlanDraft(title="test", clauses=[Clause(clause_id="C1", title="test")])
        engine.create_plan(project_id="p", plan_id="demo", draft=draft, actor=actor)
        path = tmp_path / ".planferry/plans/demo.yaml"
        engine.export_git_plan(plan_id="demo", file_path=path)
        assert path.is_file()
        revision = engine.create_revision(plan_id="demo", actor=actor)
        assert {".planferry/", ".forgecruise/"} <= set(revision.protected_paths)
        assert not (state / "forgecruise.db").exists()
    finally:
        engine.repo.close()
    (state / "forgecruise.db").touch()
    with pytest.raises(InfraError, match="Both database names"):
        database_path(state)
