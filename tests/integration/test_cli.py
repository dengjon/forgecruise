"""Integration contract tests for `forgecruise` CLI commands and `--json` outputs."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from forgecruise.cli.main import app
from typer.testing import CliRunner

cli_runner = CliRunner()


def test_cli_json_end_to_end_contract(
    tmp_path: Path, git_repo_factory: Callable[[Path], Path]
) -> None:
    uninitialized = tmp_path / "uninitialized"
    uninitialized.mkdir()

    # Missing config exits with code 2
    missing_cfg = cli_runner.invoke(app, ["spec", "list", "--path", str(uninitialized), "--json"])
    assert missing_cfg.exit_code == 2
    assert json.loads(missing_cfg.stdout)["exit_code"] == 2

    repo = git_repo_factory(tmp_path / "cli-repo")
    p_args = ["--path", str(repo)]

    # 1. init & doctor
    init_res = cli_runner.invoke(app, ["init", *p_args, "--name", "cli-demo", "--json"])
    assert init_res.exit_code == 0
    assert json.loads(init_res.stdout)["project_name"] == "cli-demo"

    doc_res = cli_runner.invoke(app, ["doctor", *p_args, "--json"])
    assert doc_res.exit_code == 0
    assert json.loads(doc_res.stdout)["ok"] is True

    # 2. spec new (feat -> requires spec review) -> check -> ready -> approve
    new_res = cli_runner.invoke(
        app,
        [
            "spec",
            "new",
            "feat",
            "timeline-api",
            "--title",
            "Add timeline API",
            "--allowed-path",
            "app/",
            *p_args,
            "--json",
        ],
    )
    assert new_res.exit_code == 0
    spec_id = json.loads(new_res.stdout)["id"]
    assert spec_id == "FEAT-001"

    chk_res = cli_runner.invoke(app, ["spec", "check", spec_id, *p_args, "--json"])
    assert chk_res.exit_code == 0
    assert json.loads(chk_res.stdout)["ok"] is True

    rdy_res = cli_runner.invoke(app, ["spec", "ready", spec_id, *p_args, "--json"])
    assert rdy_res.exit_code == 0
    assert json.loads(rdy_res.stdout)["status"] == "review_required"

    apv_res = cli_runner.invoke(app, ["spec", "approve", spec_id, *p_args, "--json"])
    assert apv_res.exit_code == 0
    assert json.loads(apv_res.stdout)["status"] == "ready"

    # 3. run once -> targets protected branch `main`, pauses at awaiting_pr_approval
    run_res = cli_runner.invoke(app, ["run", "once", "--spec", spec_id, *p_args, "--json"])
    assert run_res.exit_code == 0
    executed = json.loads(run_res.stdout)["executed_runs"]
    assert len(executed) == 1
    assert executed[0]["needs_human_gate"] == "awaiting_pr_approval"
    run_id = executed[0]["id"]

    status_res = cli_runner.invoke(app, ["run", "status", *p_args, "--json"])
    assert status_res.exit_code == 0
    assert len(json.loads(status_res.stdout)) == 1

    # 4. Distill, list, activate, and archive a lesson from the paused run
    distill_res = cli_runner.invoke(app, ["lesson", "distill", "--run", run_id, *p_args, "--json"])
    assert distill_res.exit_code == 0
    les_id = json.loads(distill_res.stdout)["id"]
    assert les_id == "LES-001"

    act_res = cli_runner.invoke(app, ["lesson", "activate", les_id, *p_args, "--json"])
    assert act_res.exit_code == 0
    assert json.loads(act_res.stdout)["status"] == "active"

    les_list = cli_runner.invoke(app, ["lesson", "list", *p_args, "--json"])
    assert les_list.exit_code == 0
    assert len(json.loads(les_list.stdout)) == 1

    arch_res = cli_runner.invoke(app, ["lesson", "archive", les_id, *p_args, "--json"])
    assert arch_res.exit_code == 0
    assert json.loads(arch_res.stdout)["status"] == "archived"

    # 5. Approve PR -> merges into main & archives spec
    pr_res = cli_runner.invoke(
        app, ["pr", "approve", spec_id, "--approver", "dennis", *p_args, "--json"]
    )
    assert pr_res.exit_code == 0
    assert json.loads(pr_res.stdout)["phase"] == "merged"

    show_res = cli_runner.invoke(app, ["spec", "show", spec_id, *p_args, "--json"])
    assert show_res.exit_code == 0
    assert json.loads(show_res.stdout)["archived"] is True

    # 6. Harness report & diagnose
    rep_res = cli_runner.invoke(app, ["harness", "report", *p_args, "--json"])
    assert rep_res.exit_code == 0
    assert json.loads(rep_res.stdout)["merged_runs"] == 1

    diag_res = cli_runner.invoke(app, ["harness", "diagnose", *p_args, "--json"])
    assert diag_res.exit_code == 0
    assert "telemetry" in json.loads(diag_res.stdout)

    # 7. Create a second spec, abort it, and check exit code 1 on unknown spec
    s2_res = cli_runner.invoke(app, ["spec", "new", "fix", "abort-me", *p_args, "--json"])
    s2_id = json.loads(s2_res.stdout)["id"]
    abort_res = cli_runner.invoke(app, ["run", "abort", s2_id, *p_args, "--json"])
    assert abort_res.exit_code == 0
    assert json.loads(abort_res.stdout)["status"] == "closed"

    missing_spec = cli_runner.invoke(app, ["spec", "show", "FIX-999", *p_args, "--json"])
    assert missing_spec.exit_code == 1
