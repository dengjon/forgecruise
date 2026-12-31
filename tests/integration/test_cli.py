"""Integration contract tests for `forgecruise` CLI commands and `--json` outputs."""

from __future__ import annotations

import base64
import json
import shlex
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from forgecruise.cli.main import app
from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_HOST,
    ENV_OWNER,
    ENV_RUNNER,
    ENV_SPEC_SCOPE,
    GitHubAppConfig,
    HostKind,
    ProjectConfig,
    RunnerKind,
    SpecIdStrategy,
    config_file_path,
    load_config,
    local_overrides_path,
    save_config,
)
from forgecruise.hosts.github import GitHostError, GitHubAppVerification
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

    # 7. Create a second spec, mark ready, abort it, and check exit code 1 on unknown spec
    s2_res = cli_runner.invoke(app, ["spec", "new", "fix", "abort-me", *p_args, "--json"])
    s2_id = json.loads(s2_res.stdout)["id"]
    s2_rdy = cli_runner.invoke(app, ["spec", "ready", s2_id, *p_args, "--json"])
    assert s2_rdy.exit_code == 0
    abort_res = cli_runner.invoke(app, ["run", "abort", s2_id, *p_args, "--json"])
    assert abort_res.exit_code == 0
    assert json.loads(abort_res.stdout)["status"] == "closed"

    missing_spec = cli_runner.invoke(app, ["spec", "show", "FIX-999", *p_args, "--json"])
    assert missing_spec.exit_code == 1


def _dummy_pem_text() -> str:
    begin = "-----" + "BEGIN RSA " + "PRIVATE KEY-----"
    end = "-----" + "END RSA " + "PRIVATE KEY-----"
    return f"{begin}\nMIIEFAKECLITESTKEYMATERIAL\n{end}\n"


def test_cli_bot_setup_verify_and_doctor_verify_bot(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_GITHUB_APP_PRIVATE_KEY, raising=False)
    monkeypatch.delenv(ENV_GITHUB_APP_PRIVATE_KEY_B64, raising=False)

    repo = git_repo_factory(tmp_path / "bot-cli-repo")
    ext_key = tmp_path / "external-secrets" / "bot.pem"
    save_config(
        repo,
        ProjectConfig(
            project_name="bot-cli-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            github_app=GitHubAppConfig(
                app_id=100001,
                installation_id=200002,
                private_key_path=str(ext_key),
                bot_name="forgecruise-bot[bot]",
                bot_email="100001+forgecruise-bot[bot]@users.noreply.github.com",
            ),
        ),
    )

    fail_verify = [False]

    class FakeTokenProvider:
        def __init__(self, config: GitHubAppConfig, **_kwargs: Any) -> None:
            self.config = config
            self._env = _kwargs.get("env")

        def verify_installation(self) -> GitHubAppVerification:
            if fail_verify[0]:
                raise GitHostError("HTTP 401: Invalid JWT")
            _ok, source = self.config.key_source_status(self._env)
            return GitHubAppVerification(
                app_id=self.config.app_id,
                installation_id=self.config.installation_id,
                bot_name=self.config.bot_name,
                bot_email=self.config.bot_email,
                key_source=source,
                expires_at="2026-12-21T21:00:00Z",
                permissions={"contents": "write", "pull_requests": "write"},
                repository_selection="selected",
                repositories=["example-org/example-repo"],
            )

    import forgecruise.bot_setup as bot_setup_mod
    import forgecruise.doctor as doctor_mod

    monkeypatch.setattr(bot_setup_mod, "GitHubAppTokenProvider", FakeTokenProvider)
    monkeypatch.setattr(doctor_mod, "GitHubAppTokenProvider", FakeTokenProvider)

    p_args = ["--path", str(repo)]
    pem_text = _dummy_pem_text()
    b64_pem = base64.b64encode(pem_text.encode("utf-8")).decode("ascii")

    # 1. Refuse writing key inside Git repository
    inside_res = cli_runner.invoke(
        app,
        ["bot", "setup", "--stdin", "--dest", str(repo / "bot.pem"), *p_args, "--json"],
        input=b64_pem,
    )
    assert inside_res.exit_code == 1
    assert "inside repository" in json.loads(inside_res.stdout)["error"]

    # 2. Install base64 PEM from stdin -> writes 0600 key & verifies live
    setup_res = cli_runner.invoke(
        app,
        ["bot", "setup", "--stdin", *p_args, "--json"],
        input=b64_pem,
    )
    assert setup_res.exit_code == 0, setup_res.stdout
    setup_data = json.loads(setup_res.stdout)
    assert setup_data["ok"] is True
    assert setup_data["verified"] is True
    assert setup_data["verification"]["repositories"] == ["example-org/example-repo"]
    assert ext_key.is_file()
    assert stat.S_IMODE(ext_key.stat().st_mode) == 0o600
    assert ext_key.read_text(encoding="utf-8") == pem_text

    # 3. Refuse overwrite without --force, succeed with --force --from-env --no-verify
    no_force_res = cli_runner.invoke(
        app,
        ["bot", "setup", "--stdin", "--no-verify", *p_args, "--json"],
        input=pem_text,
    )
    assert no_force_res.exit_code == 1
    assert "--force" in json.loads(no_force_res.stdout)["error"]

    monkeypatch.setenv(ENV_GITHUB_APP_PRIVATE_KEY_B64, b64_pem)
    env_setup_res = cli_runner.invoke(
        app,
        ["bot", "setup", "--from-env", "--force", "--no-verify", *p_args, "--json"],
    )
    assert env_setup_res.exit_code == 0
    assert json.loads(env_setup_res.stdout)["input_source"] == (
        f"env:{ENV_GITHUB_APP_PRIVATE_KEY_B64}"
    )

    # 4. `bot verify` succeeds using env-var key source
    verify_res = cli_runner.invoke(app, ["bot", "verify", *p_args, "--json"])
    assert verify_res.exit_code == 0
    verify_data = json.loads(verify_res.stdout)
    assert verify_data["ok"] is True
    assert verify_data["key_source"] == f"env:{ENV_GITHUB_APP_PRIVATE_KEY_B64}"
    assert verify_data["repositories"] == ["example-org/example-repo"]

    # 5. `doctor --verify-bot` succeeds and surfaces env key source + repos
    doc_ok = cli_runner.invoke(app, ["doctor", "--verify-bot", *p_args, "--json"])
    assert doc_ok.exit_code == 0
    doc_data = json.loads(doc_ok.stdout)
    assert doc_data["ok"] is True
    assert doc_data["github_app_key_source"] == f"env:{ENV_GITHUB_APP_PRIVATE_KEY_B64}"
    assert doc_data["github_app_verified"] is True
    assert doc_data["github_app_repositories"] == ["example-org/example-repo"]

    # 6. `doctor --verify-bot` exits 1 when live verification fails
    fail_verify[0] = True
    doc_fail = cli_runner.invoke(app, ["doctor", "--verify-bot", *p_args, "--json"])
    assert doc_fail.exit_code == 1
    doc_fail_data = json.loads(doc_fail.stdout)
    assert doc_fail_data["ok"] is False
    assert doc_fail_data["github_app_verified"] is False
    assert "Invalid JWT" in doc_fail_data["github_app_verify_error"]


def test_cli_single_repo_bot_setup_persists_without_leaking_env_overrides(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_GITHUB_APP_PRIVATE_KEY, raising=False)
    monkeypatch.delenv(ENV_GITHUB_APP_PRIVATE_KEY_B64, raising=False)

    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    repo = git_repo_factory(tmp_path / "single-bot-repo")
    p_args = ["--path", str(repo)]

    # 1. Initialize single-repo and confirm idempotency + non-JSON workspace tip
    init_res = cli_runner.invoke(app, ["init", *p_args])
    assert init_res.exit_code == 0, init_res.stdout
    assert "forgecruise workspace init" in init_res.stdout

    init_again = cli_runner.invoke(app, ["init", *p_args, "--json"])
    assert init_again.exit_code == 0, init_again.stdout

    # 2. Set transient env overrides that must NOT be persisted into config.yaml
    monkeypatch.setenv(ENV_RUNNER, "codex")
    monkeypatch.setenv(ENV_HOST, "github")

    pem_text = _dummy_pem_text()
    setup_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--app-id",
            "300003",
            "--installation-id",
            "400004",
            "--bot-name",
            "single-bot[bot]",
            "--bot-email",
            "single-bot@example.com",
            "--stdin",
            "--no-verify",
            *p_args,
            "--json",
        ],
        input=pem_text,
    )
    assert setup_res.exit_code == 0, setup_res.stdout
    data = json.loads(setup_res.stdout)
    assert data["ok"] is True
    assert data["config_updated"] is True

    default_key = fake_home / ".config" / "forgecruise" / "bot.pem"
    assert default_key.is_file()
    assert stat.S_IMODE(default_key.stat().st_mode) == 0o600
    assert data["key_path"] == str(default_key.resolve())

    # Reload without env overrides: runner/host remain mock/local and github_app is persisted
    persisted = load_config(repo, apply_overrides=False)
    assert persisted.runner == RunnerKind.MOCK
    assert persisted.host == HostKind.LOCAL
    assert persisted.github_app is not None
    assert persisted.github_app.app_id == 300003
    assert persisted.github_app.installation_id == 400004
    assert persisted.github_app.bot_name == "single-bot[bot]"
    assert persisted.github_app.bot_email == "single-bot@example.com"
    assert persisted.github_app.private_key_path == "~/.config/forgecruise/bot.pem"

    raw_yaml = config_file_path(repo).read_text(encoding="utf-8")
    assert "PRIVATE KEY" not in raw_yaml
    assert "MIIEFAKECLITESTKEYMATERIAL" not in raw_yaml

    # 3. Passing `--dest` persists `private_key_path` even when metadata flags are omitted
    ext_key = tmp_path / "external-single.pem"
    dest_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--dest",
            str(ext_key),
            "--stdin",
            "--no-verify",
            *p_args,
            "--json",
        ],
        input=pem_text,
    )
    assert dest_res.exit_code == 0, dest_res.stdout
    assert json.loads(dest_res.stdout)["config_updated"] is True
    reloaded_after_dest = load_config(repo, apply_overrides=False)
    assert reloaded_after_dest.github_app is not None
    assert reloaded_after_dest.github_app.private_key_path == str(ext_key.resolve())

    # 4. Calling bot setup without `--dest` or metadata flags keeps config_updated=False
    plain_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--force",
            "--stdin",
            "--no-verify",
            *p_args,
            "--json",
        ],
        input=pem_text,
    )
    assert plain_res.exit_code == 0, plain_res.stdout
    assert json.loads(plain_res.stdout)["config_updated"] is False


def test_cli_spec_new_and_list_owner_routing_and_scoped_id(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_OWNER, raising=False)
    monkeypatch.delenv(ENV_SPEC_SCOPE, raising=False)
    repo = git_repo_factory(tmp_path / "team-cli-repo")
    p_args = ["--path", str(repo)]

    save_config(
        repo,
        ProjectConfig(
            project_name="team-cli",
            default_branch="main",
            spec_id_strategy=SpecIdStrategy.SCOPED,
        ),
    )

    # 1. Explicit --owner, repeatable --reviewer, --dispatch-mode, and explicit --id
    res_explicit = cli_runner.invoke(
        app,
        [
            "spec",
            "new",
            "feat",
            "team-auth",
            "--title",
            "Add team auth schema",
            "--owner",
            "alice",
            "--reviewer",
            "bob",
            "--reviewer",
            "carol",
            "--dispatch-mode",
            "local",
            "--id",
            "FEAT-ALICE-009",
            *p_args,
            "--json",
        ],
    )
    assert res_explicit.exit_code == 0, res_explicit.stdout
    explicit_data = json.loads(res_explicit.stdout)
    assert explicit_data["id"] == "FEAT-ALICE-009"
    assert explicit_data["owner"] == "alice"
    assert explicit_data["reviewers"] == ["bob", "carol"]
    assert explicit_data["dispatch_mode"] == "local"

    # 2. Default owner fallback to git config user.name ("ForgeCruise Test") + scoped ID
    res_git_owner = cli_runner.invoke(
        app,
        ["spec", "new", "fix", "git-owner-default", *p_args, "--json"],
    )
    assert res_git_owner.exit_code == 0, res_git_owner.stdout
    git_data = json.loads(res_git_owner.stdout)
    assert git_data["owner"] == "ForgeCruise Test"
    assert git_data["id"] == "FIX-FT-001"
    assert git_data["dispatch_mode"] == "any"

    # 3. Fallback to FORGECRUISE_OWNER takes precedence over git config user.name
    monkeypatch.setenv(ENV_OWNER, "Dennis Smith")
    res_env_owner = cli_runner.invoke(
        app,
        [
            "spec",
            "new",
            "perf",
            "env-owner-default",
            "--dispatch-mode",
            "shared",
            *p_args,
            "--json",
        ],
    )
    assert res_env_owner.exit_code == 0, res_env_owner.stdout
    env_data = json.loads(res_env_owner.stdout)
    assert env_data["owner"] == "Dennis Smith"
    assert env_data["id"] == "PERF-DS-001"
    assert env_data["dispatch_mode"] == "shared"

    # 4. `spec list --owner alice --json` filters to alice only
    list_alice = cli_runner.invoke(app, ["spec", "list", "--owner", "alice", *p_args, "--json"])
    assert list_alice.exit_code == 0, list_alice.stdout
    alice_items = json.loads(list_alice.stdout)
    assert [item["id"] for item in alice_items] == ["FEAT-ALICE-009"]

    # 5. `spec list --owner me --json` resolves FORGECRUISE_OWNER ("Dennis Smith")
    list_me_env = cli_runner.invoke(app, ["spec", "list", "--owner", "me", *p_args, "--json"])
    assert list_me_env.exit_code == 0, list_me_env.stdout
    me_env_items = json.loads(list_me_env.stdout)
    assert [item["id"] for item in me_env_items] == ["PERF-DS-001"]

    # 6. Clearing FORGECRUISE_OWNER makes `--owner me` fall back to git user.name
    monkeypatch.delenv(ENV_OWNER, raising=False)
    list_me_git = cli_runner.invoke(app, ["spec", "list", "--owner", "me", *p_args, "--json"])
    assert list_me_git.exit_code == 0, list_me_git.stdout
    me_git_items = json.loads(list_me_git.stdout)
    assert [item["id"] for item in me_git_items] == ["FIX-FT-001"]

    # 7. Table mode displays Owner and Dispatch columns and filters accurately
    list_table = cli_runner.invoke(app, ["spec", "list", "--owner", "alice", *p_args])
    assert list_table.exit_code == 0, list_table.stdout
    assert "Owner" in list_table.stdout
    assert "Dispatch" in list_table.stdout
    assert "alice" in list_table.stdout
    assert "local" in list_table.stdout
    assert "FEAT-ALICE-009" in list_table.stdout
    assert "PERF-DS-001" not in list_table.stdout


def test_cli_integration_branch_retarget_promote_list_and_show(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    from forgecruise.config import runtime_db_path
    from forgecruise.models import RunPhase, RunRecord
    from forgecruise.store import RuntimeStore

    repo = git_repo_factory(tmp_path / "promo-cli-repo")
    p_args = ["--path", str(repo)]
    assert cli_runner.invoke(app, ["init", *p_args, "--json"]).exit_code == 0

    # 1. `spec new --base-branch` persists base_branch
    s1_res = cli_runner.invoke(
        app,
        [
            "spec",
            "new",
            "feat",
            "collab-foundation",
            "--target-branch",
            "feat/collab",
            "--base-branch",
            "main",
            "--no-spec-review",
            *p_args,
            "--json",
        ],
    )
    assert s1_res.exit_code == 0, s1_res.stdout
    s1_data = json.loads(s1_res.stdout)
    assert s1_data["target_branch"] == "feat/collab"
    assert s1_data["base_branch"] == "main"
    s1_id = s1_data["id"]

    # 2. Create two main specs (s3 depends on s2) and retarget them onto feat/collab
    s2_res = cli_runner.invoke(
        app,
        ["spec", "new", "fix", "collab-step-a", *p_args, "--json"],
    )
    s2_id = json.loads(s2_res.stdout)["id"]
    s3_res = cli_runner.invoke(
        app,
        ["spec", "new", "fix", "collab-step-b", "--depends-on", s2_id, *p_args, "--json"],
    )
    s3_id = json.loads(s3_res.stdout)["id"]

    # Retargeting only s2 fails atomically (s3 still on main depends on s2)
    bad_retarget = cli_runner.invoke(
        app,
        ["spec", "retarget", s2_id, "--target-branch", "feat/collab", *p_args, "--json"],
    )
    assert bad_retarget.exit_code == 1
    assert "incompatible branch lineage" in json.loads(bad_retarget.stdout)["error"]

    # Retargeting both s2 and s3 together succeeds
    ok_retarget = cli_runner.invoke(
        app,
        [
            "spec",
            "retarget",
            s2_id,
            s3_id,
            "--target-branch",
            "feat/collab",
            "--base-branch",
            "main",
            *p_args,
            "--json",
        ],
    )
    assert ok_retarget.exit_code == 0, ok_retarget.stdout
    retargeted = json.loads(ok_retarget.stdout)
    assert [item["id"] for item in retargeted] == [s2_id, s3_id]
    assert all(item["target_branch"] == "feat/collab" for item in retargeted)

    # 3. Runtime SQLite guard blocks retarget when an active transient run or PR exists
    s_blocked_run = json.loads(
        cli_runner.invoke(app, ["spec", "new", "fix", "running-spec", *p_args, "--json"]).stdout
    )["id"]
    s_blocked_pr = json.loads(
        cli_runner.invoke(app, ["spec", "new", "fix", "pr-spec", *p_args, "--json"]).stdout
    )["id"]
    with RuntimeStore(runtime_db_path(repo)) as store:
        store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=s_blocked_run,
                phase=RunPhase.CODING,
                branch_name=f"fc/{s_blocked_run}-running",
                target_branch="main",
            )
        )
        store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=s_blocked_pr,
                phase=RunPhase.NEEDS_HUMAN,
                branch_name=f"fc/{s_blocked_pr}-pr",
                target_branch="main",
                pr_number=7,
                pr_url="local://pr/7",
            )
        )

    blocked_run_res = cli_runner.invoke(
        app,
        ["spec", "retarget", s_blocked_run, "--target-branch", "feat/collab", *p_args, "--json"],
    )
    assert blocked_run_res.exit_code == 1
    assert "active run" in json.loads(blocked_run_res.stdout)["error"]

    blocked_pr_res = cli_runner.invoke(
        app,
        ["spec", "retarget", s_blocked_pr, "--target-branch", "feat/collab", *p_args, "--json"],
    )
    assert blocked_pr_res.exit_code == 1
    assert "PR #7" in json.loads(blocked_pr_res.stdout)["error"]

    # 4. `spec promote <branch> --into main --ready` creates Promotion Spec and passes `spec check`
    promote_res = cli_runner.invoke(
        app,
        [
            "spec",
            "promote",
            "feat/collab",
            "--into",
            "main",
            "--merge-strategy",
            "merge",
            "--base-sync",
            "merge_base",
            "--verify-cmd",
            "pytest -q",
            "--ready",
            *p_args,
            "--json",
        ],
    )
    assert promote_res.exit_code == 0, promote_res.stdout
    promo_data = json.loads(promote_res.stdout)
    promo_id = promo_data["id"]
    assert promo_id == "PROMOTE-001"
    assert promo_data["promote_from"] == "feat/collab"
    assert promo_data["target_branch"] == "main"
    assert promo_data["status"] == "ready"
    assert promo_data["merge_strategy"] == "merge"
    assert promo_data["base_sync_strategy"] == "merge_base"
    assert promo_data["verify_cmd"] == "pytest -q"
    assert promo_data["depends_on"] == sorted([s1_id, s2_id, s3_id])

    check_res = cli_runner.invoke(app, ["spec", "check", promo_id, *p_args, "--json"])
    assert check_res.exit_code == 0, check_res.stdout
    assert json.loads(check_res.stdout)["ok"] is True

    # 5. `spec list --target-branch feat/collab` includes children and Promotion Spec
    list_json = cli_runner.invoke(
        app, ["spec", "list", "--target-branch", "feat/collab", *p_args, "--json"]
    )
    assert list_json.exit_code == 0, list_json.stdout
    listed_ids = {item["id"] for item in json.loads(list_json.stdout)}
    assert listed_ids == {s1_id, s2_id, s3_id, promo_id}

    list_table = cli_runner.invoke(
        app,
        ["spec", "list", "--target-branch", "feat/collab", *p_args],
        env={"COLUMNS": "160"},
    )
    assert list_table.exit_code == 0, list_table.stdout
    assert "PROMOTE-001" in list_table.stdout
    assert "feat/collab" in list_table.stdout
    assert "0/3" in list_table.stdout

    # 6. `spec show` renders Promotion details on Promotion Spec and promotion_spec_id on child
    show_promo = cli_runner.invoke(app, ["spec", "show", promo_id, *p_args], env={"COLUMNS": "160"})
    assert show_promo.exit_code == 0, show_promo.stdout
    assert "feat/collab" in show_promo.stdout
    assert "0/3 merged" in show_promo.stdout
    assert "Merge Strategy: merge" in show_promo.stdout

    show_child = cli_runner.invoke(app, ["spec", "show", s1_id, *p_args], env={"COLUMNS": "160"})
    assert show_child.exit_code == 0, show_child.stdout
    assert "Base Branch: `main`" in show_child.stdout
    assert "Promotion Spec: PROMOTE-001" in show_child.stdout


def test_cli_modular_engine_factories_and_skeptic_verifier_wiring(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    from forgecruise.config import HostAuthConfig, ReviewPolicyConfig, resolve_workspace
    from forgecruise.factory import (
        build_engine as _build_engine,
    )
    from forgecruise.factory import (
        build_host as _build_host,
    )
    from forgecruise.factory import (
        build_runner as _build_runner,
    )
    from forgecruise.factory import (
        build_sandbox as _build_sandbox,
    )
    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.hosts.bitbucket import BitbucketAdapter
    from forgecruise.hosts.github import GitHubCLIAdapter
    from forgecruise.hosts.gitlab import GitLabAdapter
    from forgecruise.hosts.local import LocalGitAdapter
    from forgecruise.runners.antigravity import AntigravityRunner
    from forgecruise.runners.codex import CodexRunner
    from forgecruise.runners.mock import MockRunner
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.store import RuntimeStore
    from forgecruise.workspace import GitWorktreeSandbox

    repo = git_repo_factory(tmp_path / "factory-cli-repo")
    save_config(
        repo,
        ProjectConfig(
            project_name="factory-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            review_policy=ReviewPolicyConfig(
                skeptic_verifier_runner=RunnerKind.CODEX,
            ),
        ),
    )
    ctx = resolve_workspace(repo, explicit_path=True)
    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)

    # 1. Direct factory checks
    sandbox = _build_sandbox(ctx)
    assert isinstance(sandbox, GitWorktreeSandbox)
    assert sandbox.repo_root == ctx.target_repo

    assert isinstance(_build_runner(RunnerKind.MOCK), MockRunner)
    assert isinstance(_build_runner(RunnerKind.CODEX), CodexRunner)
    agy_runner = _build_runner(RunnerKind.ANTIGRAVITY, model="Gemini Neon (Medium)")
    assert isinstance(agy_runner, AntigravityRunner)
    assert agy_runner.model == "Gemini Neon (Medium)"

    with RuntimeStore(ctx.runtime_db) as store:
        assert isinstance(_build_host(ctx, store), LocalGitAdapter)

        gh_ctx = ctx.model_copy(
            update={"config": ctx.config.model_copy(update={"host": HostKind.GITHUB})}
        )
        assert isinstance(_build_host(gh_ctx, store), GitHubCLIAdapter)

        gl_ctx = ctx.model_copy(
            update={
                "config": ctx.config.model_copy(
                    update={
                        "host": HostKind.GITLAB,
                        "host_auth": HostAuthConfig(
                            provider="gitlab",
                            namespace="org",
                            repo_slug="app",
                            token_env="GL_BOT_TOKEN",
                        ),
                    }
                )
            }
        )
        gl_host = _build_host(gl_ctx, store)
        assert isinstance(gl_host, GitLabAdapter)

        bb_ctx = ctx.model_copy(
            update={
                "config": ctx.config.model_copy(
                    update={
                        "host": HostKind.BITBUCKET,
                        "host_auth": HostAuthConfig(
                            provider="bitbucket",
                            flavor="server",
                            api_base_url="https://bitbucket.example.com",
                            project_key="ENG",
                            repo_slug="app",
                            token_env="BB_BOT_TOKEN",
                        ),
                    }
                )
            }
        )
        bb_host = _build_host(bb_ctx, store)
        assert isinstance(bb_host, BitbucketAdapter)
        assert bb_host.flavor == "server"

        # 2. _build_engine preserves explicit skeptic_verifier_runner wiring
        engine = _build_engine(ctx, spec_store, lesson_store, store)
        assert isinstance(engine.sandbox, GitWorktreeSandbox)
        assert isinstance(engine.runner, MockRunner)
        assert isinstance(engine.host, LocalGitAdapter)
        assert isinstance(engine.skeptic_verifier_runner, CodexRunner)

        # 3. Antigravity primary + skeptic_verifier_model without explicit runner
        agy_ctx = ctx.model_copy(
            update={
                "config": ctx.config.model_copy(
                    update={
                        "runner": RunnerKind.ANTIGRAVITY,
                        "coding_model": "Gemini Neon (High)",
                        "review_policy": ReviewPolicyConfig(
                            skeptic_verifier_runner=None,
                            skeptic_verifier_model="Gemini Neon (Low)",
                        ),
                    }
                )
            }
        )
        agy_engine = _build_engine(agy_ctx, spec_store, lesson_store, store)
        assert isinstance(agy_engine.runner, AntigravityRunner)
        assert agy_engine.runner.model == "Gemini Neon (High)"
        assert isinstance(agy_engine.skeptic_verifier_runner, AntigravityRunner)
        assert agy_engine.skeptic_verifier_runner.model == "Gemini Neon (Low)"

        # 4. _build_engine wires converge_runner, timeouts, GitStateChannel, ControlPlaneSyncer
        from forgecruise.config import HandoffMode
        from forgecruise.handoff import ControlPlaneSyncer, GitStateChannel

        hybrid_ctx = ctx.model_copy(
            update={
                "config": ctx.config.model_copy(
                    update={
                        "runner": RunnerKind.ANTIGRAVITY,
                        "coding_model": "Gemini Neon (Medium)",
                        "converge_runner": RunnerKind.CODEX,
                        "coding_timeout_sec": 2400,
                        "review_timeout_sec": 1200,
                        "handoff_mode": HandoffMode.GIT_STATE,
                    }
                )
            }
        )
        hybrid_engine = _build_engine(hybrid_ctx, spec_store, lesson_store, store)
        assert isinstance(hybrid_engine.runner, AntigravityRunner)
        assert hybrid_engine.runner.coding_timeout_sec == 2400
        assert hybrid_engine.runner.review_timeout_sec == 1200
        assert isinstance(hybrid_engine.converge_runner, CodexRunner)
        assert hybrid_engine.converge_runner.coding_timeout_sec == 2400
        assert hybrid_engine.converge_runner.review_timeout_sec == 1200
        assert isinstance(hybrid_engine.handoff_channel, GitStateChannel)
        assert isinstance(hybrid_engine.control_plane_syncer, ControlPlaneSyncer)


def test_cli_run_once_and_daemon_role_and_owner_routing(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    repo = git_repo_factory(tmp_path / "role-cli-repo")
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "branch", "feat/cli-role"],
        cwd=repo,
        check=True,
    )
    p_args = ["--path", str(repo)]
    assert cli_runner.invoke(app, ["init", *p_args, "--json"]).exit_code == 0

    # Create two specs: one local owned by alice, one shared owned by bob
    s_alice = json.loads(
        cli_runner.invoke(
            app,
            [
                "spec",
                "new",
                "fix",
                "alice-local",
                "--target-branch",
                "feat/cli-role",
                "--owner",
                "alice",
                "--dispatch-mode",
                "local",
                *p_args,
                "--json",
            ],
        ).stdout
    )["id"]
    s_bob = json.loads(
        cli_runner.invoke(
            app,
            [
                "spec",
                "new",
                "fix",
                "bob-shared",
                "--target-branch",
                "feat/cli-role",
                "--owner",
                "bob",
                "--dispatch-mode",
                "shared",
                *p_args,
                "--json",
            ],
        ).stdout
    )["id"]
    assert cli_runner.invoke(app, ["spec", "ready", s_alice, *p_args, "--json"]).exit_code == 0
    assert cli_runner.invoke(app, ["spec", "ready", s_bob, *p_args, "--json"]).exit_code == 0

    # 1. `run once --role dispatch --owner me` with FORGECRUISE_OWNER=alice runs only s_alice
    monkeypatch.setenv(ENV_OWNER, "alice")
    disp_res = cli_runner.invoke(
        app,
        ["run", "once", "--role", "dispatch", "--owner", "me", *p_args, "--json"],
    )
    assert disp_res.exit_code == 0, disp_res.stdout
    disp_data = json.loads(disp_res.stdout)
    assert disp_data["role"] == "dispatch"
    assert disp_data["owner"] == "alice"
    assert [r["spec_id"] for r in disp_data["executed_runs"]] == [s_alice]
    assert disp_data["executed_runs"][0]["stage"] == "dispatch"

    # 2. `run once --role converge --owner alice` converges & merges s_alice
    conv_res = cli_runner.invoke(
        app,
        ["run", "once", "--role", "converge", "--owner", "alice", *p_args, "--json"],
    )
    assert conv_res.exit_code == 0, conv_res.stdout
    conv_data = json.loads(conv_res.stdout)
    assert [r["spec_id"] for r in conv_data["executed_runs"]] == [s_alice]
    assert conv_data["executed_runs"][0]["phase"] == "merged"

    # 3. `run daemon --role all --owner bob --max-cycles 1` executes & merges s_bob
    daemon_res = cli_runner.invoke(
        app,
        [
            "run",
            "daemon",
            "--role",
            "all",
            "--owner",
            "bob",
            "--interval",
            "0.2",
            "--max-cycles",
            "1",
            *p_args,
            "--json",
        ],
    )
    assert daemon_res.exit_code == 0, daemon_res.stdout
    daemon_data = json.loads(daemon_res.stdout)
    assert daemon_data["ok"] is True
    assert daemon_data["cycles"] == 1
    assert daemon_data["executed_runs"] == 1


def test_build_engine_multi_project_handoff_uses_workspace_root(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """Multi-project `git_state` binds GitStateChannel and ControlPlaneSyncer to workspace_root."""
    import subprocess

    from forgecruise.config import HandoffMode, resolve_workspace
    from forgecruise.factory import build_engine as _build_engine
    from forgecruise.handoff import ControlPlaneSyncer, GitStateChannel
    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.store import RuntimeStore

    ws_bare = tmp_path / "ws-origin.git"
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "init", "--bare", str(ws_bare)],
        check=True,
    )
    ws_root = tmp_path / "control-workspace"
    ws_root.mkdir()
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "init", "-b", "main"],
        cwd=ws_root,
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "config", "user.name", "Test"],
        cwd=ws_root,
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "config", "user.email", "t@local"],
        cwd=ws_root,
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "remote", "add", "origin", str(ws_bare)],
        cwd=ws_root,
        check=True,
    )

    repo_alpha = git_repo_factory(tmp_path / "target-alpha")
    repo_beta = git_repo_factory(tmp_path / "target-beta")

    assert cli_runner.invoke(app, ["workspace", "init", "--path", str(ws_root)]).exit_code == 0
    assert (
        cli_runner.invoke(
            app,
            [
                "project",
                "add",
                "alpha",
                "--repo-path",
                str(repo_alpha),
                "--path",
                str(ws_root),
            ],
        ).exit_code
        == 0
    )
    assert (
        cli_runner.invoke(
            app,
            [
                "project",
                "add",
                "beta",
                "--repo-path",
                str(repo_beta),
                "--path",
                str(ws_root),
            ],
        ).exit_code
        == 0
    )

    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "add", "-A"],
        cwd=ws_root,
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "commit", "-m", "init multi-project ws"],
        cwd=ws_root,
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "push", "-u", "origin", "main"],
        cwd=ws_root,
        check=True,
    )

    ctx_alpha = resolve_workspace(ws_root, project="alpha")
    ctx_beta = resolve_workspace(ws_root, project="beta")
    ctx_alpha = ctx_alpha.model_copy(
        update={
            "config": ctx_alpha.config.model_copy(update={"handoff_mode": HandoffMode.GIT_STATE})
        }
    )
    ctx_beta = ctx_beta.model_copy(
        update={
            "config": ctx_beta.config.model_copy(update={"handoff_mode": HandoffMode.GIT_STATE})
        }
    )

    with (
        RuntimeStore(ctx_alpha.runtime_db) as store_a,
        RuntimeStore(ctx_beta.runtime_db) as store_b,
    ):
        engine_a = _build_engine(
            ctx_alpha,
            FilesystemSpecStore(ctx_alpha.specs_root, repo_root=ctx_alpha.control_root),
            FilesystemLessonStore(ctx_alpha.lessons_dir),
            store_a,
        )
        engine_b = _build_engine(
            ctx_beta,
            FilesystemSpecStore(ctx_beta.specs_root, repo_root=ctx_beta.control_root),
            FilesystemLessonStore(ctx_beta.lessons_dir),
            store_b,
        )

        assert isinstance(engine_a.handoff_channel, GitStateChannel)
        assert isinstance(engine_a.control_plane_syncer, ControlPlaneSyncer)
        assert isinstance(engine_b.handoff_channel, GitStateChannel)
        assert isinstance(engine_b.control_plane_syncer, ControlPlaneSyncer)

        assert engine_a.handoff_channel.control_root == ws_root.resolve()
        assert engine_a.control_plane_syncer.control_root == ws_root.resolve()
        assert engine_b.handoff_channel.control_root == ws_root.resolve()
        assert engine_b.control_plane_syncer.control_root == ws_root.resolve()

        # Both projects share the workspace-level fc/state worktree cleanly without crashing or
        # making the workspace repo dirty.
        engine_a.sync_control_plane()
        engine_b.sync_control_plane()
        sync_a = engine_a.control_plane_syncer.sync_specs_branch()
        sync_b = engine_b.control_plane_syncer.sync_specs_branch()
        assert sync_a.status != "skipped_dirty"
        assert sync_b.status != "skipped_dirty"
        assert engine_a.handoff_channel.worktree_path == engine_b.handoff_channel.worktree_path
        assert engine_a.handoff_channel.worktree_path.is_dir()


def test_cli_doctor_and_host_wiring_for_gitlab_and_bitbucket(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forgecruise.config import HostAuthConfig

    gl_bot_secret = "glpat-doctor-secret-value-12345"
    gl_human_secret = "glpat-doctor-human-value-67890"
    bb_bot_secret = "BBDC-doctor-secret-value-54321"

    # 1. GitLab config with token_env + human_token_env
    gl_repo = git_repo_factory(tmp_path / "gl-doctor-repo")
    save_config(
        gl_repo,
        ProjectConfig(
            project_name="gl-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.GITLAB,
            host_auth=HostAuthConfig(
                provider="gitlab",
                api_base_url="https://gitlab.example.com",
                namespace="eng",
                repo_slug="gl-demo",
                bot_name="fc-gitlab-bot",
                bot_email="fc-gitlab-bot@example.com",
                token_env="TEST_GL_BOT_TOKEN",
                human_token_env="TEST_GL_HUMAN_TOKEN",
            ),
        ),
    )

    monkeypatch.delenv("TEST_GL_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TEST_GL_HUMAN_TOKEN", raising=False)

    # Missing Bot token -> doctor exits 1 with clear error
    gl_missing = cli_runner.invoke(app, ["doctor", "--path", str(gl_repo), "--json"])
    assert gl_missing.exit_code == 1
    gl_missing_data = json.loads(gl_missing.stdout)
    assert gl_missing_data["ok"] is False
    assert gl_missing_data["host"] == "gitlab"
    assert gl_missing_data["host_auth_configured"] is True
    assert gl_missing_data["host_auth_token_ok"] is False
    assert gl_missing_data["host_auth_token_source"] == "env:TEST_GL_BOT_TOKEN"
    assert gl_missing_data["host_auth_error"] is not None

    # Present Bot & Human tokens -> doctor passes in JSON and table modes without secrets
    monkeypatch.setenv("TEST_GL_BOT_TOKEN", gl_bot_secret)
    monkeypatch.setenv("TEST_GL_HUMAN_TOKEN", gl_human_secret)

    gl_ok_json = cli_runner.invoke(app, ["doctor", "--path", str(gl_repo), "--json"])
    assert gl_ok_json.exit_code == 0, gl_ok_json.stdout
    assert gl_bot_secret not in gl_ok_json.stdout
    assert gl_human_secret not in gl_ok_json.stdout
    gl_data = json.loads(gl_ok_json.stdout)
    assert gl_data["ok"] is True
    assert gl_data["host_auth_provider"] == "gitlab"
    assert gl_data["host_auth_token_ok"] is True
    assert gl_data["host_auth_token_source"] == "env:TEST_GL_BOT_TOKEN"
    assert gl_data["host_auth_human_token_ok"] is True
    assert gl_data["host_auth_human_token_source"] == "env:TEST_GL_HUMAN_TOKEN"

    gl_ok_table = cli_runner.invoke(app, ["doctor", "--path", str(gl_repo)], env={"COLUMNS": "160"})
    assert gl_ok_table.exit_code == 0, gl_ok_table.stdout
    assert "Host Auth" in gl_ok_table.stdout
    assert "env:TEST_GL_BOT_TOKEN" in gl_ok_table.stdout
    assert "env:TEST_GL_HUMAN_TOKEN" in gl_ok_table.stdout
    assert gl_bot_secret not in gl_ok_table.stdout
    assert gl_human_secret not in gl_ok_table.stdout

    # 2. Bitbucket Server config using token_file
    bb_token_file = tmp_path / "bb_bot.token"
    bb_token_file.write_text(f"{bb_bot_secret}\n", encoding="utf-8")
    bb_repo = git_repo_factory(tmp_path / "bb-doctor-repo")
    save_config(
        bb_repo,
        ProjectConfig(
            project_name="bb-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.BITBUCKET,
            host_auth=HostAuthConfig(
                provider="bitbucket",
                flavor="server",
                api_base_url="https://bitbucket.corp.internal",
                project_key="ENG",
                repo_slug="bb-demo",
                token_file=str(bb_token_file),
            ),
        ),
    )

    bb_ok_json = cli_runner.invoke(app, ["doctor", "--path", str(bb_repo), "--json"])
    assert bb_ok_json.exit_code == 0, bb_ok_json.stdout
    assert bb_bot_secret not in bb_ok_json.stdout
    bb_data = json.loads(bb_ok_json.stdout)
    assert bb_data["ok"] is True
    assert bb_data["host"] == "bitbucket"
    assert bb_data["host_auth_provider"] == "bitbucket"
    assert bb_data["host_auth_flavor"] == "server"
    assert bb_data["host_auth_token_ok"] is True
    assert bb_data["host_auth_token_source"] == f"file:{bb_token_file}"
    assert bb_data["host_auth_human_token_ok"] is False

    bb_ok_table = cli_runner.invoke(app, ["doctor", "--path", str(bb_repo)], env={"COLUMNS": "160"})
    assert bb_ok_table.exit_code == 0, bb_ok_table.stdout
    assert "provider=bitbucket, flavor=server" in bb_ok_table.stdout
    assert bb_bot_secret not in bb_ok_table.stdout

    # 3. Provider mismatch in host_auth fails doctor cleanly
    save_config(
        bb_repo,
        ProjectConfig(
            project_name="bb-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.BITBUCKET,
            host_auth=HostAuthConfig(
                provider="gitlab",
                token_file=str(bb_token_file),
            ),
        ),
    )
    bb_mismatch = cli_runner.invoke(app, ["doctor", "--path", str(bb_repo), "--json"])
    assert bb_mismatch.exit_code == 1
    mismatch_data = json.loads(bb_mismatch.stdout)
    assert mismatch_data["ok"] is False
    assert "does not match" in str(mismatch_data["host_auth_error"])


def test_cli_github_token_provider_scoped_to_github_host_only() -> None:
    from forgecruise.config import GitHubAppConfig, HostAuthConfig
    from forgecruise.factory import build_github_token_provider as _build_github_token_provider

    gh_app = GitHubAppConfig(
        app_id=12345,
        installation_id=67890,
        private_key_path="/tmp/nonexistent.pem",
    )

    gh_cfg = ProjectConfig(
        project_name="gh-proj",
        host=HostKind.GITHUB,
        github_app=gh_app,
    )
    assert _build_github_token_provider(gh_cfg) is not None

    gl_cfg = ProjectConfig(
        project_name="gl-proj",
        host=HostKind.GITLAB,
        github_app=gh_app,
        host_auth=HostAuthConfig(provider="gitlab", token_env="GL_BOT"),
    )
    assert _build_github_token_provider(gl_cfg) is None

    bb_cfg = ProjectConfig(
        project_name="bb-proj",
        host=HostKind.BITBUCKET,
        github_app=gh_app,
        host_auth=HostAuthConfig(provider="bitbucket", flavor="server", token_env="BB_BOT"),
    )
    assert _build_github_token_provider(bb_cfg) is None


def test_cli_all_projects_run_once_daemon_and_workspace_serve(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    import yaml
    from forgecruise.config import (
        WorkspaceConfig,
        load_workspace_project_context,
        save_workspace_config,
    )
    from forgecruise.models import SpecKind
    from forgecruise.specs import FilesystemSpecStore

    git_cmd = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]
    repo_a = git_repo_factory(tmp_path / "cli-repo-alpha")
    repo_b = git_repo_factory(tmp_path / "cli-repo-beta")
    for r in (repo_a, repo_b):
        subprocess.run([*git_cmd, "branch", "feat/dev"], cwd=r, check=True, capture_output=True)

    ws = tmp_path / "cli-multi-ws"
    ws.mkdir()
    save_workspace_config(
        ws,
        WorkspaceConfig(
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            max_concurrent_runs=2,
        ),
    )

    for proj_id, target_repo, owner in (("alpha", repo_a, "alice"), ("beta", repo_b, "bob")):
        p_dir = ws / "projects" / proj_id
        p_dir.mkdir(parents=True)
        (p_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": proj_id,
                    "repo_path": str(target_repo),
                    "default_branch": "main",
                    "default_verify_cmd": f"{shlex.quote(sys.executable)} -m pytest -q",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        ctx = load_workspace_project_context(ws, proj_id)
        st = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
        st.ensure_dirs()
        spec = st.create_spec(
            kind=SpecKind.FIX,
            slug=f"{proj_id}-fix",
            target_branch="feat/dev",
            owner=owner,
            allowed_paths=["app/"],
        )
        st.mark_ready(spec.id)

    # 1. Single-project `run once` at workspace root without `-p` still fails with exit code 2
    no_proj = cli_runner.invoke(app, ["run", "once", "--path", str(ws), "--json"])
    assert no_proj.exit_code == 2
    assert "no project was selected" in json.loads(no_proj.stdout)["error"].lower()

    # 2. Mutually exclusive `--all-projects --project alpha` fails cleanly with exit code 2
    conflict = cli_runner.invoke(
        app, ["run", "once", "--all-projects", "-p", "alpha", "--path", str(ws), "--json"]
    )
    assert conflict.exit_code == 2

    # 3. `run once --all-projects --owner alice` executes only alpha's spec
    once_alice = cli_runner.invoke(
        app,
        ["run", "once", "--all-projects", "--owner", "alice", "--path", str(ws), "--json"],
    )
    assert once_alice.exit_code == 0, once_alice.stdout
    alice_data = json.loads(once_alice.stdout)
    assert alice_data["ok"] is True
    assert alice_data["all_projects"] is True
    assert len(alice_data["executed_runs"]) == 1
    assert alice_data["executed_runs"][0]["project_id"] == "alpha"
    assert alice_data["executed_runs"][0]["phase"] == "merged"

    # 4. `run daemon --all-projects --max-cycles 1` executes beta's remaining spec
    daemon_res = cli_runner.invoke(
        app,
        [
            "run",
            "daemon",
            "--all-projects",
            "--interval",
            "0.2",
            "--max-cycles",
            "1",
            "--path",
            str(ws),
            "--json",
        ],
    )
    assert daemon_res.exit_code == 0, daemon_res.stdout
    daemon_data = json.loads(daemon_res.stdout)
    assert daemon_data["ok"] is True
    assert daemon_data["all_projects"] is True
    assert daemon_data["cycles"] == 1
    assert daemon_data["executed_runs"] == 1

    # 5. `serve` at workspace root mounts workspace app; `-p` mounts single project
    captured_apps: list[Any] = []

    def _fake_uvicorn_run(fastapi_app: Any, **_kwargs: Any) -> None:
        captured_apps.append(fastapi_app)

    monkeypatch.setattr(sys.modules["forgecruise.cli.main"].uvicorn, "run", _fake_uvicorn_run)

    serve_ws = cli_runner.invoke(app, ["serve", "--path", str(ws)])
    assert serve_ws.exit_code == 0, serve_ws.stdout
    assert len(captured_apps) == 1
    assert captured_apps[0].state.workspace_root == ws.resolve()

    serve_single = cli_runner.invoke(app, ["serve", "--path", str(ws), "-p", "alpha"])
    assert serve_single.exit_code == 0, serve_single.stdout
    assert len(captured_apps) == 2
    assert captured_apps[1].state.workspace_context.project_id == "alpha"


def test_cli_run_daemon_all_projects_preserves_local_project_and_env_worker_role(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitting `--role` on `run daemon --all-projects` preserves local/project/env role layers."""
    import yaml
    from forgecruise.config import (
        ENV_WORKER_ROLE,
        WorkerRole,
        WorkspaceConfig,
        load_workspace_project_context,
        save_workspace_config,
    )
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.workspace_daemon import WorkspaceDaemon

    repo_a = git_repo_factory(tmp_path / "role-repo-alpha")
    repo_b = git_repo_factory(tmp_path / "role-repo-beta")
    ws = tmp_path / "role-ws"
    ws.mkdir()
    save_workspace_config(
        ws,
        WorkspaceConfig(
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            worker_role=WorkerRole.ALL,
        ),
    )

    for proj_id, target_repo in (("alpha", repo_a), ("beta", repo_b)):
        p_dir = ws / "projects" / proj_id
        p_dir.mkdir(parents=True)
        (p_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": proj_id,
                    "repo_path": str(target_repo),
                    "default_branch": "main",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        ctx = load_workspace_project_context(ws, proj_id)
        FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root).ensure_dirs()

    (ws / ".forgecruise" / "local.yaml").write_text(
        yaml.safe_dump(
            {
                "worker_role": "dispatch",
                "projects": {"beta": {"worker_role": "converge"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    observed_roles: list[tuple[str, WorkerRole]] = []
    seen_run_forever_role: list[Any] = []
    orig_run_forever = WorkspaceDaemon.run_forever

    def _spy_run_forever(self: WorkspaceDaemon, **kwargs: Any) -> Any:
        seen_run_forever_role.append(kwargs.get("worker_role"))
        return orig_run_forever(self, **kwargs)

    cli_run = sys.modules["forgecruise.cli.run"]
    orig_build_engine = cli_run.build_engine

    def _spy_build_engine(
        ctx: Any,
        spec_store: Any,
        lesson_store: Any,
        store: Any,
        **kwargs: Any,
    ) -> Any:
        engine = orig_build_engine(ctx, spec_store, lesson_store, store, **kwargs)
        orig_select = engine.select_dispatchable_specs

        def _capture_select(*args: Any, **select_kwargs: Any) -> Any:
            observed_roles.append((ctx.project_id, select_kwargs["worker_role"]))
            return orig_select(*args, **select_kwargs)

        engine.select_dispatchable_specs = _capture_select
        return engine

    monkeypatch.setattr(WorkspaceDaemon, "run_forever", _spy_run_forever)
    monkeypatch.setattr(cli_run, "build_engine", _spy_build_engine)
    monkeypatch.delenv(ENV_WORKER_ROLE, raising=False)

    # 1. Without --role: local.yaml global (dispatch) and per-project (beta=converge) are preserved
    res_local = cli_runner.invoke(
        app,
        [
            "run",
            "daemon",
            "--all-projects",
            "--interval",
            "0.2",
            "--max-cycles",
            "1",
            "--path",
            str(ws),
        ],
    )
    assert res_local.exit_code == 0, res_local.stdout
    assert "role=dispatch" in res_local.stdout
    assert seen_run_forever_role == [None]
    assert dict(observed_roles) == {
        "alpha": WorkerRole.DISPATCH,
        "beta": WorkerRole.CONVERGE,
    }

    # 2. With FORGECRUISE_WORKER_ROLE env override: banner and projects reflect env override
    observed_roles.clear()
    seen_run_forever_role.clear()
    monkeypatch.setenv(ENV_WORKER_ROLE, "converge")

    res_env = cli_runner.invoke(
        app,
        [
            "run",
            "daemon",
            "--all-projects",
            "--interval",
            "0.2",
            "--max-cycles",
            "1",
            "--path",
            str(ws),
        ],
    )
    assert res_env.exit_code == 0, res_env.stdout
    assert "role=converge" in res_env.stdout
    assert seen_run_forever_role == [None]
    assert dict(observed_roles) == {
        "alpha": WorkerRole.CONVERGE,
        "beta": WorkerRole.CONVERGE,
    }


def test_cli_hybrid_orca_engine_wiring_from_local_yaml(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    import yaml
    from forgecruise.ade.orca import OrcaAgentRunner, OrcaWorktreeSandbox
    from forgecruise.config import (
        local_overrides_path,
        resolve_workspace,
    )
    from forgecruise.factory import build_engine as _build_engine
    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.runners.antigravity import AntigravityRunner
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.store import RuntimeStore

    repo = git_repo_factory(tmp_path / "orca-wire-repo")
    save_config(
        repo,
        ProjectConfig(
            project_name="orca-wire",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            coding_timeout_sec=2100,
            review_timeout_sec=750,
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "sandbox": "orca",
                "runner": "orca",
                "review_runner": "antigravity",
                "review_model": "Gemini Neon (High)",
                "orca": {
                    "cli_bin": "orca-ide",
                    "coding_agent": "codex",
                    "turn_timeout_sec": 600,
                },
            }
        ),
        encoding="utf-8",
    )

    ctx = resolve_workspace(repo, explicit_path=True, env={})
    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    with RuntimeStore(ctx.runtime_db) as store:
        engine = _build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)

    assert isinstance(engine.sandbox, OrcaWorktreeSandbox)
    assert isinstance(engine.runner, OrcaAgentRunner)
    assert engine.runner.coding_timeout_sec == 2100
    assert engine.runner.review_timeout_sec == 750
    assert engine.runner.orca_config.coding_agent == "codex"
    assert isinstance(engine.review_runner, AntigravityRunner)
    assert engine.review_runner.model == "Gemini Neon (High)"
    assert engine.review_runner.review_timeout_sec == 750


def test_cli_atomic_primitives_and_run_precheck_end_to_end(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    import subprocess

    import yaml
    from forgecruise.config import (
        HandoffMode,
        WorkspaceConfig,
        load_workspace_project_context,
        save_workspace_config,
    )
    from forgecruise.handoff import GitStateChannel
    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.models import Lesson, LessonStatus, SpecKind
    from forgecruise.specs import FilesystemSpecStore

    git_cmd = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]
    repo = git_repo_factory(tmp_path / "atomic-repo")
    subprocess.run([*git_cmd, "branch", "feat/dev"], cwd=repo, check=True, capture_output=True)

    # Enable git_state handoff mode in a single-repo git repository
    save_config(
        repo,
        ProjectConfig(
            project_name="atomic-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            handoff_mode=HandoffMode.GIT_STATE,
            default_verify_cmd=f"{shlex.quote(sys.executable)} -m pytest -q",
        ),
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    lesson_store = FilesystemLessonStore(repo / "specs" / "lessons")
    lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Keep calculator pure",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Editing app/",
            guidance="Do not introduce side effects in app/calculator.py.",
        )
    )

    upstream = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="upstream-dep",
        target_branch="feat/dev",
        allowed_paths=["app/"],
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="atomic-fix",
        target_branch="feat/dev",
        depends_on=[upstream.id],
        allowed_paths=["app/"],
    )

    # 1. `run precheck` is idle (exit 1) before any spec is ready
    idle_precheck = cli_runner.invoke(app, ["run", "precheck", "--path", str(repo), "--json"])
    assert idle_precheck.exit_code == 1
    idle_data = json.loads(idle_precheck.stdout)
    assert idle_data["actionable"] is False
    assert idle_data["count"] == 0

    # 2. `spec claim` rejects draft spec and unmet dependencies
    draft_claim = cli_runner.invoke(app, ["spec", "claim", spec.id, "--path", str(repo), "--json"])
    assert draft_claim.exit_code == 1
    assert "not claimable" in json.loads(draft_claim.stdout)["error"].lower()

    spec_store.mark_ready(spec.id)
    unmet_claim = cli_runner.invoke(app, ["spec", "claim", spec.id, "--path", str(repo), "--json"])
    assert unmet_claim.exit_code == 1
    assert "unmet dependencies" in json.loads(unmet_claim.stdout)["error"].lower()

    # Archive/merge upstream dependency so spec becomes actionable
    spec_store.archive_spec(upstream.id)

    # 3. `run precheck` now exits 0 with actionable work (single-repo)
    active_precheck = cli_runner.invoke(app, ["run", "precheck", "--path", str(repo), "--json"])
    assert active_precheck.exit_code == 0, active_precheck.stdout
    active_data = json.loads(active_precheck.stdout)
    assert active_data["actionable"] is True
    assert active_data["count"] == 1
    assert active_data["pending"][0]["spec_id"] == spec.id

    # 4. `spec claim` claims in fc/state (same-host reclaim allowed) and returns contract + lessons
    claim_res = cli_runner.invoke(
        app,
        [
            "spec",
            "claim",
            spec.id,
            "--ade-provider",
            "orca",
            "--workspace-ref",
            "repo-1::/tmp/wt",
            "--session-ref",
            "orca_session_id:s1",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert claim_res.exit_code == 0, claim_res.stdout
    claim_data = json.loads(claim_res.stdout)
    assert claim_data["ok"] is True
    assert claim_data["spec_id"] == spec.id
    assert len(claim_data["spec_sha"]) == 64
    assert claim_data["branch_name"] == f"fc/{spec.id}-atomic-fix"
    assert [les["id"] for les in claim_data["lessons"]] == ["LES-001"]
    assert claim_data["claimed_in_handoff"] is True
    assert claim_data["envelope"]["ade_provider"] == "orca"
    assert claim_data["envelope"]["ade_session_ref"] == "orca_session_id:s1"

    # Same host reclaim succeeds deterministically
    reclaim_res = cli_runner.invoke(app, ["spec", "claim", spec.id, "--path", str(repo), "--json"])
    assert reclaim_res.exit_code == 0, reclaim_res.stdout

    # Prepare an isolated worktree for atomic stage checks
    wt_dir = tmp_path / "atomic-wt"
    subprocess.run(
        [*git_cmd, "worktree", "add", "-B", claim_data["branch_name"], str(wt_dir), "feat/dev"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    base_sha = subprocess.run(
        [*git_cmd, "rev-parse", "HEAD"], cwd=wt_dir, check=True, capture_output=True, text=True
    ).stdout.strip()

    # Make an allowed change inside app/
    (wt_dir / "app" / "atomic_mod.py").write_text("VALUE = 42\n", encoding="utf-8")

    # 5. `check paths` exits 0 when clean
    chk_ok = cli_runner.invoke(
        app,
        [
            "check",
            "paths",
            spec.id,
            "--worktree",
            str(wt_dir),
            "--base-sha",
            base_sha,
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert chk_ok.exit_code == 0, chk_ok.stdout
    assert json.loads(chk_ok.stdout)["passed"] is True

    # 6. `verify` exits 0 on pass and 1 on failure
    ver_ok = cli_runner.invoke(
        app,
        [
            "verify",
            spec.id,
            "--worktree",
            str(wt_dir),
            "--stage",
            "dispatch",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert ver_ok.exit_code == 0, ver_ok.stdout
    assert json.loads(ver_ok.stdout)["ok"] is True

    ver_fail = cli_runner.invoke(
        app,
        [
            "verify",
            spec.id,
            "--worktree",
            str(wt_dir),
            "--cmd",
            "exit 1",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert ver_fail.exit_code == 1
    assert json.loads(ver_fail.stdout)["ok"] is False

    # 7. `review` exits 0 with MockRunner (0 blocking findings)
    rev_ok = cli_runner.invoke(
        app,
        [
            "review",
            spec.id,
            "--worktree",
            str(wt_dir),
            "--base-sha",
            base_sha,
            "--runner",
            "mock",
            "--round",
            "0",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert rev_ok.exit_code == 0, rev_ok.stdout
    rev_data = json.loads(rev_ok.stdout)
    assert rev_data["ok"] is True
    assert rev_data["passed"] is True

    # 8. Touch unauthorized protected path -> check paths fails & pr handoff blocks pre-commit
    unauthorized_file = wt_dir / "tests" / "test_sneaky.py"
    unauthorized_file.write_text("assert True\n", encoding="utf-8")

    chk_bad = cli_runner.invoke(
        app,
        [
            "check",
            "paths",
            spec.id,
            "--worktree",
            str(wt_dir),
            "--base-sha",
            base_sha,
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert chk_bad.exit_code == 1
    assert "tests/test_sneaky.py" in json.loads(chk_bad.stdout)["unauthorized_protected"]

    bad_handoff = cli_runner.invoke(
        app,
        [
            "pr",
            "handoff",
            spec.id,
            "--worktree",
            str(wt_dir),
            "--base-sha",
            base_sha,
            "--ade-provider",
            "orca",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert bad_handoff.exit_code == 1
    bad_ho_data = json.loads(bad_handoff.stdout)
    assert bad_ho_data["ok"] is False
    assert bad_ho_data["gate"] == "path_boundary_violation"
    assert bad_ho_data["envelope"]["state"] == "needs_human"
    # Verify HEAD did NOT advance (unauthorized file was NOT committed)
    head_after_bad = subprocess.run(
        [*git_cmd, "rev-parse", "HEAD"], cwd=wt_dir, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert head_after_bad == base_sha

    # Remove unauthorized file -> `pr handoff` commits, opens PR, and publishes `ready_for_converge`
    unauthorized_file.unlink()
    good_handoff = cli_runner.invoke(
        app,
        [
            "pr",
            "handoff",
            spec.id,
            "--worktree",
            str(wt_dir),
            "--base-sha",
            base_sha,
            "--coding-ms",
            "1200",
            "--review-ms",
            "400",
            "--rounds",
            "1",
            "--ade-provider",
            "orca",
            "--workspace-ref",
            "repo-1::/tmp/wt",
            "--session-ref",
            "orca_session_id:s1",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert good_handoff.exit_code == 0, good_handoff.stdout
    ho_data = json.loads(good_handoff.stdout)
    assert ho_data["ok"] is True
    assert ho_data["envelope"]["state"] == "ready_for_converge"
    assert ho_data["envelope"]["pr_number"] is not None
    assert ho_data["envelope"]["coding_ms"] == 1200
    assert ho_data["envelope"]["local_review_ms"] == 400
    assert ho_data["envelope"]["dispatch_rounds"] == 1
    assert ho_data["envelope"]["ade_provider"] == "orca"
    channel = GitStateChannel(repo, single_repo=True)
    stored_env = channel.get_envelope(None, spec.id)
    assert stored_env is not None
    assert stored_env.state.value == "ready_for_converge"

    # 9. `run precheck --all-projects` across multi-project workspace (exit 0 vs 1)
    ws = tmp_path / "precheck-ws"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))
    proj_dir = ws / "projects" / "alpha"
    proj_dir.mkdir(parents=True)
    (proj_dir / "config.yaml").write_text(
        yaml.safe_dump({"project_name": "alpha", "repo_path": str(repo), "default_branch": "main"}),
        encoding="utf-8",
    )
    ws_ctx = load_workspace_project_context(ws, "alpha")
    ws_store = FilesystemSpecStore(ws_ctx.specs_root, repo_root=ws_ctx.control_root)
    ws_store.ensure_dirs()

    ws_idle = cli_runner.invoke(
        app, ["run", "precheck", "--all-projects", "--path", str(ws), "--json"]
    )
    assert ws_idle.exit_code == 1
    assert json.loads(ws_idle.stdout)["actionable"] is False

    ws_spec = ws_store.create_spec(
        kind=SpecKind.FIX, slug="ws-ready", target_branch="feat/dev", allowed_paths=["app/"]
    )
    ws_store.mark_ready(ws_spec.id)

    ws_active = cli_runner.invoke(
        app, ["run", "precheck", "--all-projects", "--path", str(ws), "--json"]
    )
    assert ws_active.exit_code == 0, ws_active.stdout
    ws_active_data = json.loads(ws_active.stdout)
    assert ws_active_data["actionable"] is True
    assert ws_active_data["all_projects"] is True
    assert ws_active_data["pending"][0]["project_id"] == "alpha"
    assert ws_active_data["pending"][0]["spec_id"] == ws_spec.id


def test_cli_doctor_reports_orca_cli_and_runtime_health(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yaml
    from forgecruise.config import OrcaConfig, SandboxKind, local_overrides_path

    repo = git_repo_factory(tmp_path / "orca-doctor-repo")
    fake_orca_bin = tmp_path / "orca-ide-mock"
    fake_orca_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_orca_bin.chmod(0o755)

    save_config(
        repo,
        ProjectConfig(
            project_name="orca-doc",
            default_branch="main",
            sandbox=SandboxKind.ORCA,
            runner=RunnerKind.ORCA,
            review_runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            orca=OrcaConfig(),
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump({"orca": {"cli_bin": str(fake_orca_bin)}}),
        encoding="utf-8",
    )

    seen_calls: list[list[str]] = []
    running_flag = [True]

    def _fake_orca_status(self: Any) -> dict[str, Any]:
        seen_calls.append([self.cli_bin, "status", "--json"])
        return {"ok": True, "result": {"app": {"running": running_flag[0]}}}

    import forgecruise.doctor as doctor_mod

    monkeypatch.setattr(doctor_mod.OrcaCLIClient, "status", _fake_orca_status)

    # 1. Healthy Orca runtime -> doctor exits 0 and reports orca fields
    ok_res = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert ok_res.exit_code == 0, ok_res.stdout
    ok_data = json.loads(ok_res.stdout)
    assert ok_data["ok"] is True
    assert ok_data["sandbox"] == "orca"
    assert ok_data["runner"] == "orca"
    assert ok_data["review_runner"] == "mock"
    assert ok_data["orca_required"] is True
    assert ok_data["orca_available"] is True
    assert ok_data["orca_status_ok"] is True
    assert ok_data["orca_cli_bin"] == str(fake_orca_bin)
    assert all("open" not in cmd for cmd in seen_calls)

    # 2. Orca runtime reporting app.running=false fails doctor cleanly without invoking `orca open`
    running_flag[0] = False
    down_res = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert down_res.exit_code == 1
    down_data = json.loads(down_res.stdout)
    assert down_data["ok"] is False
    assert down_data["orca_status_ok"] is False
    assert "app.running=false" in str(down_data["orca_error"])
    assert all("open" not in cmd for cmd in seen_calls)


def test_cli_doctor_orca_runtime_installed_agents_stage_effort_and_linux_hint(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import forgecruise.doctor as doctor_mod
    import yaml
    from forgecruise.config import OrcaConfig, SandboxKind, local_overrides_path
    from forgecruise.models import ReasoningEffort

    repo = git_repo_factory(tmp_path / "orca-doctor-hardened")
    fake_orca_bin = tmp_path / "orca-ide-mock"
    fake_orca_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_orca_bin.chmod(0o755)

    status_payload: dict[str, Any] = {
        "ok": True,
        "result": {
            "app": {"running": True},
            "runtime": {"reachable": True, "state": "ready"},
        },
    }
    installed_payload: dict[str, Any] = {
        "ok": True,
        "result": {"agents": [{"id": "codex", "installed": True}, {"id": "claude"}]},
    }

    monkeypatch.setattr(doctor_mod.OrcaCLIClient, "status", lambda self: status_payload)
    monkeypatch.setattr(doctor_mod.OrcaCLIClient, "agent_installed", lambda self: installed_payload)

    def _save(
        *,
        runner: RunnerKind = RunnerKind.ORCA,
        converge_runner: RunnerKind | None = None,
        coding_model: str | None = None,
        coding_effort: ReasoningEffort | None = None,
        converge_model: str | None = None,
        converge_effort: ReasoningEffort | None = None,
        coding_agent: str = "codex",
        cli_bin: str | None = str(fake_orca_bin),
    ) -> None:
        save_config(
            repo,
            ProjectConfig(
                project_name="orca-doc-hardened",
                default_branch="main",
                sandbox=SandboxKind.ORCA,
                runner=runner,
                review_runner=RunnerKind.MOCK,
                converge_runner=converge_runner,
                coding_model=coding_model,
                coding_effort=coding_effort,
                converge_model=converge_model,
                converge_effort=converge_effort,
                host=HostKind.LOCAL,
                orca=OrcaConfig(coding_agent=coding_agent),
            ),
        )
        local_path = local_overrides_path(repo)
        if cli_bin is not None:
            local_path.write_text(
                yaml.safe_dump({"orca": {"cli_bin": cli_bin}}),
                encoding="utf-8",
            )
        elif local_path.exists():
            local_path.unlink()

    # 1. Runtime reachable=True & state=ready + installed coding_agent -> healthy
    _save(coding_agent="codex", coding_model="gpt-5", coding_effort=ReasoningEffort.HIGH)
    res_ok = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_ok.exit_code == 0, res_ok.stdout
    assert json.loads(res_ok.stdout)["ok"] is True

    # 2. runtime.reachable=false fails doctor
    status_payload = {
        "ok": True,
        "result": {"app": {"running": True}, "runtime": {"reachable": False, "state": "ready"}},
    }
    res_unreach = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_unreach.exit_code == 1
    data_unreach = json.loads(res_unreach.stdout)
    assert data_unreach["ok"] is False
    assert data_unreach["orca_status_ok"] is False
    assert "runtime.reachable=false" in str(data_unreach["orca_error"])

    # 3. runtime.state not in {"ready", "connected"} fails doctor
    status_payload = {
        "ok": True,
        "result": {"app": {"running": True}, "runtime": {"reachable": True, "state": "starting"}},
    }
    res_state = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_state.exit_code == 1
    data_state = json.loads(res_state.stdout)
    assert data_state["ok"] is False
    assert "runtime.state='starting'" in str(data_state["orca_error"])

    # 4. Missing configured coding_agent in `agent installed` fails with installed IDs
    status_payload = {
        "ok": True,
        "result": {"app": {"running": True}, "runtime": {"reachable": True, "state": "connected"}},
    }
    _save(coding_agent="antigravity")
    res_agent = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_agent.exit_code == 1
    data_agent = json.loads(res_agent.stdout)
    assert data_agent["ok"] is False
    assert "antigravity" in str(data_agent["orca_error"])
    assert "codex" in str(data_agent["orca_error"])

    # 5. Best-effort degradation when `agent installed` returns no `agents` list
    installed_payload = {"ok": True, "result": {}}
    res_degrade = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_degrade.exit_code == 0, res_degrade.stdout
    assert json.loads(res_degrade.stdout)["ok"] is True

    # 6. Stage-aware (model, effort): sandbox=orca + headless runner + coding_effort=high PASSES
    _save(runner=RunnerKind.MOCK, coding_model=None, coding_effort=ReasoningEffort.HIGH)
    res_headless = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_headless.exit_code == 0, res_headless.stdout
    assert json.loads(res_headless.stdout)["ok"] is True

    # 7. Stage-aware (model, effort): runner=orca + coding_effort=high without coding_model FAILS
    _save(runner=RunnerKind.ORCA, coding_model=None, coding_effort=ReasoningEffort.HIGH)
    res_no_model = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_no_model.exit_code == 1
    data_no_model = json.loads(res_no_model.stdout)
    assert data_no_model["ok"] is False
    assert "coding_model" in str(data_no_model["orca_error"])
    assert "coding_effort: null" in str(data_no_model["orca_error"])

    # 8. Stage-aware: converge_runner=orca + converge_effort=high without model FAILS
    _save(
        runner=RunnerKind.MOCK,
        converge_runner=RunnerKind.ORCA,
        coding_effort=ReasoningEffort.HIGH,
        converge_model=None,
        converge_effort=ReasoningEffort.HIGH,
    )
    res_conv = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_conv.exit_code == 1
    data_conv = json.loads(res_conv.stdout)
    assert data_conv["ok"] is False
    assert "converge" in str(data_conv["orca_error"])
    assert "converge_model" in str(data_conv["orca_error"])

    # 9. Linux missing `orca-ide` surfaces shim & local.yaml hint
    _save(runner=RunnerKind.MOCK, cli_bin=None)
    monkeypatch.setattr(doctor_mod.sys, "platform", "linux")
    monkeypatch.setattr(doctor_mod, "resolve_orca_cli_bin", lambda _bin: "orca-ide")
    real_which = doctor_mod.shutil.which
    monkeypatch.setattr(
        doctor_mod.shutil,
        "which",
        lambda name: None if name == "orca-ide" else real_which(name),
    )
    res_hint = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_hint.exit_code == 1
    data_hint = json.loads(res_hint.stdout)
    assert data_hint["ok"] is False
    assert "~/.config/orca/linux-orca-cli-shim/orca-ide" in str(data_hint["orca_error"])
    assert "orca.cli_bin" in str(data_hint["orca_error"])
    assert "local.yaml" in str(data_hint["orca_error"])


def test_cli_doctor_reports_config_error_on_orca_runner_with_terminal_surface(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """`forgecruise doctor` fails closed with `config_error` for orca runner + terminal surface."""
    from forgecruise.config import OrcaConfig, SandboxKind

    repo = git_repo_factory(tmp_path / "doctor-orca-terminal")

    for bad_cfg, stage_label in (
        (
            ProjectConfig(
                project_name="orca-term-runner",
                default_branch="main",
                sandbox=SandboxKind.ORCA,
                runner=RunnerKind.ORCA,
                orca=OrcaConfig(surface="terminal"),
            ),
            "runner: orca",
        ),
        (
            ProjectConfig(
                project_name="orca-term-converge",
                default_branch="main",
                sandbox=SandboxKind.ORCA,
                runner=RunnerKind.MOCK,
                converge_runner=RunnerKind.ORCA,
                orca=OrcaConfig(surface="terminal"),
            ),
            "converge_runner: orca",
        ),
    ):
        save_config(repo, bad_cfg)
        res = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
        assert res.exit_code == 2, res.stdout
        data = json.loads(res.stdout)
        assert data["ok"] is False
        assert data["config_valid"] is False
        assert stage_label in str(data["config_error"])
        assert "orca.surface: chat" in str(data["config_error"])

    # sandbox: orca + headless runner + surface: terminal keeps config_valid=True
    import yaml
    from forgecruise.config import local_overrides_path

    save_config(
        repo,
        ProjectConfig(
            project_name="orca-term-sandbox",
            default_branch="main",
            sandbox=SandboxKind.ORCA,
            runner=RunnerKind.MOCK,
            orca=OrcaConfig(surface="terminal"),
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump({"orca": {"cli_bin": "/nonexistent/orca-ide"}}),
        encoding="utf-8",
    )
    res_sandbox = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    data_sandbox = json.loads(res_sandbox.stdout)
    assert data_sandbox["config_valid"] is True
    assert data_sandbox["config_error"] is None


def test_cli_run_once_drain_executes_multi_wave_parallel_and_dependent_dag(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """`forgecruise run once --drain --json` drains multi-wave parallel + dependent Specs."""
    import subprocess

    repo = git_repo_factory(tmp_path / "drain-cli-repo")
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "branch", "feat/drain"],
        cwd=repo,
        check=True,
    )
    save_config(
        repo,
        ProjectConfig(
            project_name="drain-demo",
            default_branch="main",
            max_concurrent_runs=2,
            max_concurrent_verify=1,
            max_concurrent_agent_calls=2,
            default_verify_cmd="pytest -q",
            prepend_worktree_pythonpath=True,
        ),
    )
    p_args = ["--path", str(repo)]

    s1 = json.loads(
        cli_runner.invoke(
            app,
            [
                "spec",
                "new",
                "fix",
                "wave-one-a",
                "--target-branch",
                "feat/drain",
                "--allowed-path",
                "app/",
                *p_args,
                "--json",
            ],
        ).stdout
    )["id"]
    s2 = json.loads(
        cli_runner.invoke(
            app,
            [
                "spec",
                "new",
                "fix",
                "wave-one-b",
                "--target-branch",
                "feat/drain",
                "--allowed-path",
                "docs/",
                *p_args,
                "--json",
            ],
        ).stdout
    )["id"]
    s3 = json.loads(
        cli_runner.invoke(
            app,
            [
                "spec",
                "new",
                "fix",
                "wave-two-dep",
                "--target-branch",
                "feat/drain",
                "--depends-on",
                s1,
                "--depends-on",
                s2,
                "--allowed-path",
                "app/",
                *p_args,
                "--json",
            ],
        ).stdout
    )["id"]
    for spec_id in (s1, s2, s3):
        assert cli_runner.invoke(app, ["spec", "ready", spec_id, *p_args, "--json"]).exit_code == 0

    drain_res = cli_runner.invoke(app, ["run", "once", "--drain", *p_args, "--json"])
    assert drain_res.exit_code == 0, drain_res.stdout
    drain_data = json.loads(drain_res.stdout)
    assert drain_data["ok"] is True
    executed = drain_data["executed_runs"]
    assert {run["spec_id"] for run in executed} == {s1, s2, s3}
    assert all(run["phase"] == "merged" for run in executed)

    for spec_id in (s1, s2, s3):
        show_data = json.loads(
            cli_runner.invoke(app, ["spec", "show", spec_id, *p_args, "--json"]).stdout
        )
        assert show_data["archived"] is True


def test_cli_process_file_lock_blocks_concurrent_run_once_and_daemon(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """Active `ProcessFileLock` causes concurrent `run once` and `run daemon` to exit 1."""
    from forgecruise.config import resolve_workspace
    from forgecruise.scheduler import ProcessFileLock

    repo = git_repo_factory(tmp_path / "lock-cli-repo")
    p_args = ["--path", str(repo)]
    assert cli_runner.invoke(app, ["init", *p_args, "--json"]).exit_code == 0

    ctx = resolve_workspace(repo, explicit_path=True)
    lock_path = ctx.state_dir / "orchestrator.lock"

    with ProcessFileLock(lock_path, mode="daemon"):
        once_res = cli_runner.invoke(app, ["run", "once", *p_args, "--json"])
        assert once_res.exit_code == 1
        once_data = json.loads(once_res.stdout)
        assert once_data["ok"] is False
        assert "already running" in once_data["error"]
        assert "mode=daemon" in once_data["error"]

        daemon_res = cli_runner.invoke(
            app, ["run", "daemon", "--max-cycles", "1", *p_args, "--json"]
        )
        assert daemon_res.exit_code == 1
        daemon_data = json.loads(daemon_res.stdout)
        assert daemon_data["ok"] is False
        assert "already running" in daemon_data["error"]
        assert "mode=daemon" in daemon_data["error"]

    # After lock release, daemon runs cleanly and preserves the additive JSON contract
    ok_daemon = cli_runner.invoke(
        app, ["run", "daemon", "--interval", "0.2", "--max-cycles", "1", *p_args, "--json"]
    )
    assert ok_daemon.exit_code == 0, ok_daemon.stdout
    ok_data = json.loads(ok_daemon.stdout)
    assert ok_data["ok"] is True
    assert ok_data["role"] == "all"
    assert ok_data["owner"] is None
    assert ok_data["cycles"] == 1
    assert ok_data["executed_runs"] == 0
    assert ok_data["interrupted_in_flight"] == 0

    # Non-JSON startup banner includes concurrency=<N>
    banner_res = cli_runner.invoke(
        app, ["run", "daemon", "--interval", "0.2", "--max-cycles", "1", *p_args]
    )
    assert banner_res.exit_code == 0, banner_res.stdout
    assert "concurrency=2" in banner_res.stdout


def test_cli_build_engine_wires_shared_locks_and_semaphores(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """`build_engine` shares one `GitRepoLocks` plus verify/agent semaphores across adapters."""
    from forgecruise.config import resolve_workspace
    from forgecruise.factory import build_engine as _build_engine
    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.store import RuntimeStore
    from forgecruise.workspace import GitWorktreeSandbox

    repo = git_repo_factory(tmp_path / "wired-locks-repo")
    save_config(
        repo,
        ProjectConfig(
            project_name="wired-locks",
            default_branch="main",
            max_concurrent_runs=3,
            max_concurrent_verify=1,
            max_concurrent_agent_calls=2,
        ),
    )
    ctx = resolve_workspace(repo, explicit_path=True)
    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)

    with RuntimeStore(ctx.runtime_db) as store:
        engine = _build_engine(ctx, spec_store, lesson_store, store)
        assert isinstance(engine.sandbox, GitWorktreeSandbox)
        assert engine.repo_locks is engine.sandbox.repo_locks
        assert engine.repo_locks is engine.host.repo_locks  # type: ignore[attr-defined]
        assert engine.sandbox.verify_semaphore is not None
        assert engine.review_orchestrator.agent_call_semaphore is not None


def test_cli_api_parity_for_specs_and_harness(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """`spec list --json` == `GET /api/specs` (incl. fc/state) & `harness diagnose` == API."""
    from fastapi.testclient import TestClient
    from forgecruise.api.app import create_app
    from forgecruise.config import HandoffMode, runtime_db_path
    from forgecruise.handoff import GitStateChannel
    from forgecruise.models import (
        HandoffEnvelope,
        HandoffStage,
        HandoffState,
        NeedsHumanGate,
        RunPhase,
        RunRecord,
        SpecKind,
        StepKind,
        StepStatus,
        TimelineStep,
        compute_spec_sha,
    )
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.store import RuntimeStore

    repo = git_repo_factory(tmp_path / "parity-repo")
    save_config(
        repo,
        ProjectConfig(
            project_name="parity-demo",
            default_branch="main",
            handoff_mode=HandoffMode.GIT_STATE,
        ),
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="alice-handoff",
        title="Spec with remote handoff",
        target_branch="main",
        owner="alice",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s1.id)
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="bob-archived",
        title="Archived spec by bob",
        target_branch="main",
        owner="bob",
        allowed_paths=["app/"],
    )
    spec_store.archive_spec(s2.id)

    channel = GitStateChannel(repo, single_repo=True)
    channel.publish_envelope(
        HandoffEnvelope(
            project_id="parity-demo",
            spec_id=s1.id,
            spec_sha=compute_spec_sha(spec_store.get_spec(s1.id)),
            owner="alice",
            executor_host="laptop-parity",
            stage=HandoffStage.DISPATCH,
            state=HandoffState.NEEDS_HUMAN,
            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            reason="Failed remote verify with token ghp_ParitySecret1234567890",
            error_excerpt="Bearer parity-bearer-secret-999",
        )
    )

    with RuntimeStore(runtime_db_path(repo)) as store:
        store.create_run(
            RunRecord(
                id="run-001",
                spec_id=s2.id,
                phase=RunPhase.NEEDS_HUMAN,
                branch_name=f"fc/{s2.id}",
                target_branch="main",
                autofix_round=2,
                needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                status_reason="Verify failed with ghp_RunSecret1234567890",
            )
        )
        store.add_step(
            TimelineStep(
                id="st-1",
                run_id="run-001",
                round_num=2,
                kind=StepKind.VERIFY,
                status=StepStatus.FAILED,
                summary="pytest failed",
            )
        )

    api_app = create_app(repo, web_dist_dir=tmp_path / "no-dist")
    with TestClient(api_app) as client:
        # Spec list parity with identical filters (including fc/state projection + redaction)
        for cli_flags, api_params in (
            ([], {}),
            (["--owner", "alice"], {"owner": "alice"}),
            (
                ["--no-include-body", "--no-include-archived"],
                {"include_body": "false", "include_archived": "false"},
            ),
        ):
            cli_res = cli_runner.invoke(
                app, ["spec", "list", "--path", str(repo), *cli_flags, "--json"]
            )
            assert cli_res.exit_code == 0, cli_res.stdout
            api_res = client.get("/api/specs", params=api_params)
            assert api_res.status_code == 200
            assert json.loads(cli_res.stdout) == api_res.json()
            assert "ghp_ParitySecret" not in cli_res.stdout
            assert "parity-bearer-secret" not in cli_res.stdout

        # Harness diagnose parity (including resolved_spec_ids + owner filter + redaction)
        for cli_flags, api_params in (
            ([], {}),
            (["--owner", "bob"], {"owner": "bob"}),
        ):
            cli_h = cli_runner.invoke(
                app, ["harness", "diagnose", "--path", str(repo), *cli_flags, "--json"]
            )
            assert cli_h.exit_code == 0, cli_h.stdout
            api_h = client.get("/api/harness", params=api_params)
            assert api_h.status_code == 200
            assert json.loads(cli_h.stdout) == api_h.json()
            assert "ghp_RunSecret" not in cli_h.stdout


def test_bot_setup_hardening_atomic_verify_rollback_symlinks_permissions_and_forbidden_roots(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify bot_setup atomic verify-before-replace, rollback, symlink, perms, forbidden_roots."""
    import forgecruise.bot_setup as bot_setup_mod
    import yaml
    from forgecruise.config import WorkspaceConfig, save_workspace_config, workspace_config_path

    ws = tmp_path / "bot-ws"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.GITHUB))
    proj_repo = git_repo_factory(tmp_path / "registered-proj-repo")
    proj_dir = ws / "projects" / "svc"
    proj_dir.mkdir(parents=True)
    (proj_dir / "config.yaml").write_text(
        yaml.safe_dump({"project_name": "svc", "repo_path": str(proj_repo)}),
        encoding="utf-8",
    )

    pem_old = _dummy_pem_text()
    pem_new = pem_old.replace("MIIEFAKECLITESTKEYMATERIAL", "MIIENEWCANDIDATEKEYMAT9999")
    secure_dir = tmp_path / "brand-new-secrets" / "nested"
    key_dest = secure_dir / "bot.pem"

    verify_behavior = {"mode": "ok", "seen_paths": []}

    class _VerifySpyProvider:
        def __init__(self, config: GitHubAppConfig, **_kwargs: Any) -> None:
            self.config = config

        def verify_installation(self) -> GitHubAppVerification:
            verify_behavior["seen_paths"].append(self.config.private_key_path)
            if verify_behavior["mode"] == "fail":
                raise GitHostError("HTTP 401: ghp_LeakedTokenInError99999")
            return GitHubAppVerification(
                app_id=self.config.app_id,
                installation_id=self.config.installation_id,
                bot_name=self.config.bot_name,
                bot_email=self.config.bot_email,
                key_source=f"file:{self.config.private_key_path}",
                expires_at="2026-12-30T00:00:00Z",
                permissions={"contents": "write"},
                repository_selection="selected",
                repositories=["org/svc"],
            )

    monkeypatch.setattr(bot_setup_mod, "GitHubAppTokenProvider", _VerifySpyProvider)

    # 1. Rejects path inside ANY registered project's target_repo (and symlink alias into it)
    inside_proj = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--app-id",
            "101",
            "--installation-id",
            "202",
            "--dest",
            str(proj_repo / "secret.pem"),
            "--stdin",
            "--no-verify",
            "--path",
            str(ws),
            "--json",
        ],
        input=pem_old,
    )
    assert inside_proj.exit_code == 1
    assert "inside repository" in json.loads(inside_proj.stdout)["error"]

    # 2. Rejects symlink destination explicitly
    real_target = tmp_path / "real-outside.pem"
    real_target.write_text("existing", encoding="utf-8")
    symlink_dest = tmp_path / "link-bot.pem"
    symlink_dest.symlink_to(real_target)
    sym_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--app-id",
            "101",
            "--installation-id",
            "202",
            "--dest",
            str(symlink_dest),
            "--force",
            "--stdin",
            "--no-verify",
            "--path",
            str(ws),
            "--json",
        ],
        input=pem_old,
    )
    assert sym_res.exit_code == 1
    assert "symlink" in json.loads(sym_res.stdout)["error"].lower()

    # 3. Initial setup creates new parent dirs with 0o700, key with 0o600, verifies staged tmp file
    ok_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--app-id",
            "101",
            "--installation-id",
            "202",
            "--dest",
            str(key_dest),
            "--stdin",
            "--path",
            str(ws),
            "--json",
        ],
        input=pem_old,
    )
    assert ok_res.exit_code == 0, ok_res.stdout
    assert stat.S_IMODE(secure_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(secure_dir.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(key_dest.stat().st_mode) == 0o600
    assert key_dest.read_text(encoding="utf-8") == pem_old
    # Verification ran against the staged temp file, NOT the final path yet
    assert verify_behavior["seen_paths"][-1] != str(key_dest)

    # 4. Failed verification preserves BOTH existing key AND existing workspace.yaml untouched
    ws_yaml_before = workspace_config_path(ws).read_text(encoding="utf-8")
    verify_behavior["mode"] = "fail"
    fail_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--app-id",
            "999",
            "--installation-id",
            "888",
            "--dest",
            str(key_dest),
            "--force",
            "--stdin",
            "--path",
            str(ws),
            "--json",
        ],
        input=pem_new,
    )
    assert fail_res.exit_code == 1
    fail_err = json.loads(fail_res.stdout)["error"]
    assert "ghp_LeakedTokenInError" not in fail_err
    assert "[REDACTED]" in fail_err
    assert key_dest.read_text(encoding="utf-8") == pem_old
    assert workspace_config_path(ws).read_text(encoding="utf-8") == ws_yaml_before

    # 5. Rollback restores previous key bytes if config commit fails after key replacement
    verify_behavior["mode"] = "ok"

    def _boom_save(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("simulated disk full")

    monkeypatch.setattr(bot_setup_mod, "save_workspace_config", _boom_save)
    rb_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--app-id",
            "333",
            "--dest",
            str(key_dest),
            "--force",
            "--stdin",
            "--path",
            str(ws),
            "--json",
        ],
        input=pem_new,
    )
    assert rb_res.exit_code == 1
    assert "restored prior key state" in json.loads(rb_res.stdout)["error"]
    assert key_dest.read_text(encoding="utf-8") == pem_old


def test_cli_doctor_exit2_effective_runners_spec_model_flags_and_lock_intents(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify doctor exit code 2 & runners, spec new model flags, and lock/intent semantics."""
    from forgecruise.config import (
        ReviewPolicyConfig,
        resolve_workspace,
        runtime_db_path,
    )
    from forgecruise.models import ControlIntentKind, ControlIntentStatus
    from forgecruise.scheduler import ProcessFileLock
    from forgecruise.store import RuntimeStore

    # 1. Invalid config exits with code 2 (both JSON and Rich table with markup escaping)
    bad_dir = tmp_path / "invalid-cfg-[bold red]"
    bad_dir.mkdir()
    doc_invalid_json = cli_runner.invoke(app, ["doctor", "--path", str(bad_dir), "--json"])
    assert doc_invalid_json.exit_code == 2
    assert json.loads(doc_invalid_json.stdout)["config_valid"] is False
    doc_invalid_table = cli_runner.invoke(app, ["doctor", "--path", str(bad_dir)])
    assert doc_invalid_table.exit_code == 2

    # 2. Doctor reports effective_runners across all 4 stages and checks converge/verifier bins
    repo = git_repo_factory(tmp_path / "cli-lock-repo")
    save_config(
        repo,
        ProjectConfig(
            project_name="cli-[bold]demo[/bold]",
            default_branch="main",
            runner=RunnerKind.MOCK,
            coding_model="model-a",
            review_model="model-b",
            converge_runner=RunnerKind.MOCK,
            review_policy=ReviewPolicyConfig(
                skeptic_verifier_runner=RunnerKind.MOCK,
                skeptic_verifier_model="model-v",
            ),
        ),
    )
    doc_ok = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert doc_ok.exit_code == 0, doc_ok.stdout
    doc_data = json.loads(doc_ok.stdout)
    assert doc_data["effective_runners"]["coding"]["model"] == "model-a"
    assert doc_data["effective_runners"]["review"]["model"] == "model-b"
    assert doc_data["effective_runners"]["skeptic_verifier"]["model"] == "model-v"
    assert doc_data["converge_runner_bin_ok"] is True
    assert doc_data["skeptic_verifier_runner_bin_ok"] is True

    # Rich table escapes `[bold]` cleanly without raising markup errors
    assert cli_runner.invoke(app, ["doctor", "--path", str(repo)]).exit_code == 0

    # 3. `spec new` forwards --coding-model/--coding-effort/--review-model/--review-effort
    spec_res = cli_runner.invoke(
        app,
        [
            "spec",
            "new",
            "fix",
            "model-opts",
            "--coding-model",
            "gpt-5",
            "--coding-effort",
            "high",
            "--review-model",
            "gemini-pro",
            "--review-effort",
            "low",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert spec_res.exit_code == 0, spec_res.stdout
    spec_data = json.loads(spec_res.stdout)
    assert spec_data["coding_model"] == "gpt-5"
    assert spec_data["coding_effort"] == "high"
    assert spec_data["review_model"] == "gemini-pro"
    assert spec_data["review_effort"] == "low"

    # 4. `run once --drain --spec` validation fails cleanly with exit code 2
    bad_drain = cli_runner.invoke(
        app, ["run", "once", "--drain", "--spec", spec_data["id"], "--path", str(repo), "--json"]
    )
    assert bad_drain.exit_code == 2

    # 5. Lock-busy vs live-daemon ControlIntent `accepted` semantics
    ctx = resolve_workspace(repo, explicit_path=True)
    lock_path = ctx.state_dir / "orchestrator.lock"

    # 5a. Non-daemon holder (`mode="run_once"`) -> busy error (exit 1), ZERO intents enqueued
    with ProcessFileLock(lock_path, mode="run_once"):
        busy_retry = cli_runner.invoke(
            app, ["run", "retry", spec_data["id"], "--path", str(repo), "--json"]
        )
        assert busy_retry.exit_code == 1
        assert "non-daemon" in json.loads(busy_retry.stdout)["error"]

        busy_abort = cli_runner.invoke(
            app, ["run", "abort", spec_data["id"], "--path", str(repo), "--json"]
        )
        assert busy_abort.exit_code == 1
        assert "non-daemon" in json.loads(busy_abort.stdout)["error"]

        busy_approve = cli_runner.invoke(
            app, ["pr", "approve", spec_data["id"], "--path", str(repo), "--json"]
        )
        assert busy_approve.exit_code == 1
        assert "non-daemon" in json.loads(busy_approve.stdout)["error"]

        skip_once = cli_runner.invoke(
            app, ["run", "once", "--skip-if-locked", "--path", str(repo), "--json"]
        )
        assert skip_once.exit_code == 0
        assert json.loads(skip_once.stdout)["skipped_locked"] is True

    with RuntimeStore(runtime_db_path(repo)) as store:
        assert store.list_pending_intents() == []
        from forgecruise.models import NeedsHumanGate, RunPhase, RunRecord

        store.create_run(
            RunRecord(
                id="run-001",
                spec_id=spec_data["id"],
                branch_name="fc/test",
                target_branch="main",
                phase=RunPhase.NEEDS_HUMAN,
                needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
                pr_number=53,
                head_sha="a" * 40,
            )
        )

    # 5b. Live daemon holder (`mode="daemon"`) -> enqueues ControlIntent, returns accepted/pending
    with ProcessFileLock(lock_path, mode="daemon"):
        with ProcessFileLock(ctx.state_dir / "intents.lock", mode="upgrade"):
            for command in (
                ["retry", spec_data["id"]],
                ["approve-boundary", spec_data["id"], "--sha", "a" * 40],
            ):
                busy = cli_runner.invoke(app, ["run", *command, "--path", str(repo), "--json"])
                assert busy.exit_code == 1
                assert "intents.lock" in json.loads(busy.stdout)["error"]
        acc_retry = cli_runner.invoke(
            app, ["run", "retry", spec_data["id"], "--path", str(repo), "--json"]
        )
        assert acc_retry.exit_code == 0, acc_retry.stdout
        r_data = json.loads(acc_retry.stdout)
        assert r_data["ok"] is True
        assert r_data["accepted"] is True
        assert r_data["status"] == ControlIntentStatus.PENDING.value
        assert r_data["completed"] is False
        assert isinstance(r_data["intent_id"], int)

        acc_approve = cli_runner.invoke(
            app,
            [
                "pr",
                "approve",
                spec_data["id"],
                "--approver",
                "dennis",
                "--path",
                str(repo),
                "--json",
            ],
        )
        assert acc_approve.exit_code == 0, acc_approve.stdout
        a_data = json.loads(acc_approve.stdout)
        assert a_data["accepted"] is True
        assert a_data["completed"] is False

    with RuntimeStore(runtime_db_path(repo)) as store:
        pending = store.list_pending_intents()
        assert {item.kind for item in pending} == {
            ControlIntentKind.RETRY,
            ControlIntentKind.APPROVE_PR,
        }

    # 6. `serve --host 0.0.0.0` emits visibility warning before starting uvicorn
    called_uvicorn: list[tuple[str, int]] = []
    monkeypatch.setattr(
        sys.modules["forgecruise.cli.main"].uvicorn,
        "run",
        lambda _app, host, port, **_kw: called_uvicorn.append((host, port)),
    )
    serve_res = cli_runner.invoke(app, ["serve", "--host", "0.0.0.0", "--path", str(repo)])
    assert serve_res.exit_code == 0
    assert called_uvicorn == [("0.0.0.0", 8787)]
    assert "visibility warning" in serve_res.output.lower()


def test_cli_json_error_envelopes_redaction_and_daemon_all_projects_exit_code(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify clean JSON errors on invalid config/specs, full redaction, and daemon error exit."""
    import yaml
    from forgecruise.config import (
        ENV_OWNER,
        WorkspaceConfig,
        load_workspace_project_context,
        save_workspace_config,
    )
    from forgecruise.engine import PathBoundaryViolationError
    from forgecruise.models import (
        FindingSeverity,
        FindingVerificationVerdict,
        HandoffEnvelope,
        HandoffStage,
        HandoffState,
        PathBoundaryCheck,
        ReviewFinding,
        ReviewResult,
        RunPhase,
        RunRecord,
        SpecKind,
    )
    from forgecruise.scheduler import SchedulerSummary
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.workspace_daemon import (
        ProjectTickOutcome,
        WorkspaceDaemon,
        WorkspaceTickResult,
    )

    # 1. Invalid workspace.yaml -> clean JSON exit code 2 for bot verify/setup, project list,
    #    and run precheck --all-projects --owner me
    bad_ws = tmp_path / "bad-ws"
    (bad_ws / ".forgecruise").mkdir(parents=True)
    (bad_ws / ".forgecruise" / "workspace.yaml").write_text(
        ":\n  - [invalid yaml", encoding="utf-8"
    )

    monkeypatch.delenv(ENV_OWNER, raising=False)
    for argv in (
        ["bot", "verify", "--path", str(bad_ws), "--json"],
        ["bot", "setup", "--path", str(bad_ws), "--json"],
        ["project", "list", "--path", str(bad_ws), "--json"],
        ["run", "precheck", "--all-projects", "--owner", "me", "--path", str(bad_ws), "--json"],
    ):
        res = cli_runner.invoke(app, argv)
        assert res.exit_code == 2, f"{argv}: {res.stdout}"
        parsed = json.loads(res.stdout)
        assert parsed["ok"] is False
        assert parsed["error"]

    # 2. Corrupt sibling spec.md -> clean JSON exit code 1 for harness report/diagnose & spec claim
    repo = git_repo_factory(tmp_path / "corrupt-spec-repo")
    save_config(repo, ProjectConfig(project_name="corrupt-demo", default_branch="main"))
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    good_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="good-spec",
        allowed_paths=["app/"],
        spec_review=False,
    )
    spec_store.mark_ready(good_spec.id)
    bad_spec_dir = repo / "specs" / "active" / "FIX-999-corrupt"
    bad_spec_dir.mkdir(parents=True)
    (bad_spec_dir / "spec.md").write_text("---\nid: [broken\n---\n", encoding="utf-8")

    for argv in (
        ["harness", "report", "--path", str(repo), "--json"],
        ["harness", "diagnose", "--path", str(repo), "--json"],
        ["spec", "claim", good_spec.id, "--path", str(repo), "--json"],
    ):
        res = cli_runner.invoke(app, argv)
        assert res.exit_code == 1, f"{argv}: {res.stdout}"
        parsed = json.loads(res.stdout)
        assert parsed["ok"] is False
        assert parsed["error"]

    # Clean up corrupt sibling spec for subsequent tests
    (bad_spec_dir / "spec.md").unlink()
    bad_spec_dir.rmdir()

    # 3. Secret redaction in `review --json` and Rich output (findings, verdicts, ledger)
    secret_tok = "ghp_SecretToken1234567890abcdef"
    wt_dir = tmp_path / "fake-wt"
    wt_dir.mkdir()
    cli_spec_mod = sys.modules["forgecruise.cli.spec"]

    class _FakeSandbox:
        def resolve_base_sha(self, _wt: Path, _ref: str) -> str:
            return "a" * 40

        def get_head_sha(self, _wt: Path) -> str:
            return "b" * 40

        def get_diff(self, _wt: Path, _base: str) -> str:
            return "diff --git a/app/x.py b/app/x.py"

        def check_path_boundaries(self, _wt: Path, _base: str, _spec: Any) -> PathBoundaryCheck:
            return PathBoundaryCheck(passed=True, changed_files=["app/x.py"])

    class _FakeReviewOrchestrator:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def execute_review(self, **_kwargs: Any) -> ReviewResult:
            from forgecruise.models import (
                CodeAnchor,
                LedgerResolutionVerdict,
                ReviewCompletionStatus,
            )

            anchor = CodeAnchor(
                side="head",
                file_path="app/x.py",
                start_line=1,
                end_line=1,
                quote=f"SECRET = '{secret_tok}'",
            )
            return ReviewResult(
                summary=f"Blocked by {secret_tok}",
                incomplete_reason=f"Incomplete due to {secret_tok}",
                completion_status=ReviewCompletionStatus.INCOMPLETE,
                output_log=f"log {secret_tok}",
                findings=[
                    ReviewFinding(
                        id="f-1",
                        run_id="review-1",
                        round_num=0,
                        severity=FindingSeverity.MAJOR,
                        title=f"Leak {secret_tok}",
                        detail=f"Detail {secret_tok}",
                        evidence_trace=f"Trace {secret_tok}",
                        disposition_reason=f"Reason {secret_tok}",
                        changed_anchor=anchor,
                        impact_anchor=anchor.model_copy(update={"quote": f"call('{secret_tok}')"}),
                    )
                ],
                verdicts=[
                    FindingVerificationVerdict(
                        finding_id="f-1",
                        confirmed=True,
                        rationale=f"Confirmed {secret_tok}",
                    )
                ],
                ledger_resolutions=[
                    LedgerResolutionVerdict(
                        finding_id="f-1",
                        status="unresolved",
                        rationale=f"Still leaking {secret_tok}",
                        still_blocking_detail=f"Bearer {secret_tok}",
                        anchors=[anchor],
                    )
                ],
            )

    monkeypatch.setattr(cli_spec_mod, "build_sandbox", lambda _ctx: _FakeSandbox())
    monkeypatch.setattr(cli_spec_mod, "ReviewOrchestrator", _FakeReviewOrchestrator)

    rev_json = cli_runner.invoke(
        app,
        ["review", good_spec.id, "--worktree", str(wt_dir), "--path", str(repo), "--json"],
    )
    assert rev_json.exit_code == 1
    assert secret_tok not in rev_json.stdout
    rev_payload = json.loads(rev_json.stdout)
    assert "[REDACTED]" in rev_payload["findings"][0]["title"]
    assert "[REDACTED]" in rev_payload["findings"][0]["detail"]
    assert "[REDACTED]" in rev_payload["findings"][0]["evidence_trace"]
    assert "[REDACTED]" in rev_payload["findings"][0]["disposition_reason"]
    assert "[REDACTED]" in rev_payload["findings"][0]["changed_anchor"]["quote"]
    assert "[REDACTED]" in rev_payload["findings"][0]["impact_anchor"]["quote"]
    assert "[REDACTED]" in rev_payload["verdicts"][0]["rationale"]
    assert "[REDACTED]" in rev_payload["ledger_resolutions"][0]["rationale"]
    assert "[REDACTED]" in rev_payload["ledger_resolutions"][0]["still_blocking_detail"]
    assert "[REDACTED]" in rev_payload["ledger_resolutions"][0]["anchors"][0]["quote"]
    assert "[REDACTED]" in rev_payload["incomplete_reason"]

    rev_rich = cli_runner.invoke(
        app,
        ["review", good_spec.id, "--worktree", str(wt_dir), "--path", str(repo)],
    )
    assert rev_rich.exit_code == 1
    assert secret_tok not in rev_rich.output
    assert "incomplete" in rev_rich.output.lower()

    # 4. Secret redaction in `pr handoff` (both success and PathBoundaryViolationError)
    class _FakeHandoffEngine:
        handoff_channel = None

        def __init__(self, mode: str) -> None:
            self._mode = mode

        def handoff_worktree(self, *_args: Any, **_kwargs: Any) -> HandoffEnvelope:
            if self._mode == "boundary":
                raise PathBoundaryViolationError(
                    PathBoundaryCheck(
                        passed=False,
                        changed_files=["secret.txt"],
                        reason=f"Touched forbidden path with {secret_tok}",
                    )
                )
            return HandoffEnvelope(
                project_id="corrupt-demo",
                spec_id=good_spec.id,
                spec_sha="a" * 64,
                executor_host="local",
                stage=HandoffStage.HANDOFF,
                state=HandoffState.READY_FOR_CONVERGE,
                branch_name="fc/test",
                head_sha="b" * 40,
                pr_number=7,
                pr_url=f"https://bot:{secret_tok}@github.com/org/repo/pull/7",
                reason=f"Ready with {secret_tok}",
                error_excerpt=f"Excerpt {secret_tok}",
            )

    monkeypatch.setattr(cli_spec_mod, "build_engine", lambda *_a, **_kw: _FakeHandoffEngine("ok"))
    ho_ok = cli_runner.invoke(
        app,
        ["pr", "handoff", good_spec.id, "--worktree", str(wt_dir), "--path", str(repo), "--json"],
    )
    assert ho_ok.exit_code == 0, ho_ok.stdout
    assert secret_tok not in ho_ok.stdout
    assert "[REDACTED]" in ho_ok.stdout

    monkeypatch.setattr(
        cli_spec_mod, "build_engine", lambda *_a, **_kw: _FakeHandoffEngine("boundary")
    )
    ho_err = cli_runner.invoke(
        app,
        ["pr", "handoff", good_spec.id, "--worktree", str(wt_dir), "--path", str(repo), "--json"],
    )
    assert ho_err.exit_code == 1
    assert secret_tok not in ho_err.stdout
    assert "[REDACTED]" in json.loads(ho_err.stdout)["boundary"]["reason"]

    # 5. `run once --all-projects --json` redacts `projects[*]` and `run daemon --all-projects`
    #    returns ok=false and exit code 1 when project_errors is non-empty
    ws = tmp_path / "err-ws"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))
    p_dir = ws / "projects" / "alpha"
    p_dir.mkdir(parents=True)
    (p_dir / "config.yaml").write_text(
        yaml.safe_dump({"project_name": "alpha", "repo_path": str(repo), "default_branch": "main"}),
        encoding="utf-8",
    )
    load_workspace_project_context(ws, "alpha")

    leaked_run = RunRecord(
        id="run-001",
        project_id="alpha",
        spec_id=good_spec.id,
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/test",
        target_branch="main",
        status_reason=f"Push failed with {secret_tok}",
        pr_url=f"https://bot:{secret_tok}@github.com/org/repo/pull/1",
    )
    monkeypatch.setattr(
        WorkspaceDaemon,
        "tick",
        lambda self, **_kw: WorkspaceTickResult(
            workspace_root=str(ws),
            role="all",
            projects=[
                ProjectTickOutcome(
                    project_id="alpha",
                    recovered_runs=[leaked_run],
                    executed_runs=[leaked_run],
                    error=f"Project err {secret_tok}",
                )
            ],
            recovered_runs=[leaked_run],
            executed_runs=[leaked_run],
            errors={"alpha": f"Project err {secret_tok}"},
        ),
    )
    once_res = cli_runner.invoke(
        app, ["run", "once", "--all-projects", "--path", str(ws), "--json"]
    )
    assert once_res.exit_code == 1
    assert secret_tok not in once_res.stdout
    once_payload = json.loads(once_res.stdout)
    assert once_payload["ok"] is False
    assert "[REDACTED]" in once_payload["projects"][0]["error"]
    assert "[REDACTED]" in once_payload["projects"][0]["executed_runs"][0]["status_reason"]

    monkeypatch.setattr(
        WorkspaceDaemon,
        "run_forever",
        lambda self, **_kw: (
            SchedulerSummary(cycles=1, project_errors={"alpha": f"Daemon err {secret_tok}"}),
            False,
            "",
        ),
    )
    daemon_res = cli_runner.invoke(
        app,
        [
            "run",
            "daemon",
            "--all-projects",
            "--max-cycles",
            "1",
            "--path",
            str(ws),
            "--json",
        ],
    )
    assert daemon_res.exit_code == 1
    assert secret_tok not in daemon_res.stdout
    daemon_payload = json.loads(daemon_res.stdout)
    assert daemon_payload["ok"] is False
    assert "[REDACTED]" in daemon_payload["errors"]["alpha"]


def test_cli_init_pr_template_is_opt_in_and_non_destructive(
    tmp_path: Path, git_repo_factory: Callable[[Path], Path]
) -> None:
    from forgecruise.scaffold import render_pr_template

    repo_default = git_repo_factory(tmp_path / "repo-default")
    res_default = cli_runner.invoke(app, ["init", "--path", str(repo_default), "--json"])
    assert res_default.exit_code == 0
    default_payload = json.loads(res_default.stdout)
    assert "pr_template_created" not in default_payload
    assert not (repo_default / ".github" / "pull_request_template.md").exists()

    repo_opt_in = git_repo_factory(tmp_path / "repo-opt-in")
    res_create = cli_runner.invoke(
        app, ["init", "--path", str(repo_opt_in), "--pr-template", "--json"]
    )
    assert res_create.exit_code == 0
    create_payload = json.loads(res_create.stdout)
    assert create_payload["pr_template_created"] is True
    tpl_path = repo_opt_in / ".github" / "pull_request_template.md"
    assert tpl_path.is_file()
    assert tpl_path.read_text(encoding="utf-8") == render_pr_template()

    # Custom existing template must NEVER be overwritten on subsequent `init --pr-template`
    custom_text = "## Custom PR Template\nKeep me intact.\n"
    tpl_path.write_text(custom_text, encoding="utf-8")
    res_preserve = cli_runner.invoke(
        app, ["init", "--path", str(repo_opt_in), "--pr-template", "--json"]
    )
    assert res_preserve.exit_code == 0
    preserve_payload = json.loads(res_preserve.stdout)
    assert preserve_payload["pr_template_created"] is False
    assert tpl_path.read_text(encoding="utf-8") == custom_text


def test_cli_run_drain_daemon_status_and_db_backup_end_to_end(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """End-to-end CLI tests for `run drain`, `run daemon-status --json`, and `db backup --json`."""
    import os
    import sqlite3
    import subprocess
    import time

    from forgecruise.config import runtime_db_path, state_dir_path
    from forgecruise.scheduler import ProcessFileLock
    from forgecruise.store import RuntimeStore

    repo = git_repo_factory(tmp_path / "cli-drain-repo")
    p_args = ["--path", str(repo)]
    assert cli_runner.invoke(app, ["init", *p_args, "--json"]).exit_code == 0

    state_dir = state_dir_path(repo)
    lock_path = state_dir / "orchestrator.lock"
    state_path = state_dir / "daemon_state.json"

    # 1. `run daemon-status --json` on stopped repo is strictly read-only (creates no lock/state)
    st_stopped = cli_runner.invoke(app, ["run", "daemon-status", *p_args, "--json"])
    assert st_stopped.exit_code == 0, st_stopped.stdout
    st_data = json.loads(st_stopped.stdout)
    assert st_data["ok"] is True
    assert st_data["alive"] is False
    assert st_data["state"] == "stopped"
    assert st_data["active_runs_count"] == 0
    assert not lock_path.exists()
    assert not state_path.exists()

    # 2. `run drain` when already stopped -> exit 0 and enqueues ZERO orphan intents
    drain_stopped = cli_runner.invoke(app, ["run", "drain", *p_args, "--json"])
    assert drain_stopped.exit_code == 0, drain_stopped.stdout
    drain_stopped_data = json.loads(drain_stopped.stdout)
    assert drain_stopped_data["ok"] is True
    assert drain_stopped_data["already_stopped"] is True
    assert drain_stopped_data["drained"] is True
    with RuntimeStore(runtime_db_path(repo), read_only=True) as ro_store:
        assert ro_store.list_pending_intents() == []

    # 3. `run drain` rejects non-daemon holder (`tick`) and workspace_daemon holder on project lock
    with ProcessFileLock(lock_path, mode="tick", scope="project:cli-drain-repo"):
        tick_drain = cli_runner.invoke(app, ["run", "drain", *p_args, "--json"])
        assert tick_drain.exit_code == 1
        assert "tick" in json.loads(tick_drain.stdout)["error"]

    with ProcessFileLock(lock_path, mode="workspace_daemon", scope="project:cli-drain-repo"):
        ws_holder_drain = cli_runner.invoke(app, ["run", "drain", *p_args, "--json"])
        assert ws_holder_drain.exit_code == 1
        assert "--all-projects" in json.loads(ws_holder_drain.stdout)["error"]

    # 4. Live subprocess daemon -> `run daemon-status --json` sees running -> `run drain --wait`
    #    drains cleanly with receipt verification and exit 0.
    repo_root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root)
    daemon_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "forgecruise.cli.main",
            "run",
            "daemon",
            "--path",
            str(repo),
            "--interval",
            "0.2",
            "--json",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        live_status: dict[str, Any] = {}
        while time.monotonic() < deadline:
            res = cli_runner.invoke(app, ["run", "daemon-status", *p_args, "--json"])
            assert res.exit_code == 0, res.stdout
            live_status = json.loads(res.stdout)
            if live_status.get("alive") and live_status.get("heartbeat") is not None:
                break
            time.sleep(0.05)
        assert live_status.get("alive") is True
        assert live_status.get("state") == "running"
        assert live_status.get("pid") == daemon_proc.pid
        assert live_status.get("stale_state_file") is False

        with ProcessFileLock(state_dir / "intents.lock", mode="upgrade"):
            busy = cli_runner.invoke(app, ["run", "drain", *p_args, "--json"])
            assert busy.exit_code == 1
            assert "intents.lock" in json.loads(busy.stdout)["error"]
        drain_wait = cli_runner.invoke(
            app,
            [
                "run",
                "drain",
                "--wait",
                "--timeout-sec",
                "15",
                "--poll-interval",
                "0.05",
                *p_args,
                "--json",
            ],
        )
        assert drain_wait.exit_code == 0, drain_wait.stdout
        drain_data = json.loads(drain_wait.stdout)
        assert drain_data["ok"] is True
        assert drain_data["already_stopped"] is False
        assert drain_data["drained"] is True
        assert drain_data["receipt"]["exit_reason"] == "drained"
        assert drain_data["receipt"]["interrupted_in_flight"] == 0

        d_stdout, d_stderr = daemon_proc.communicate(timeout=10.0)
        assert daemon_proc.returncode == 0, f"stderr={d_stderr}\nstdout={d_stdout}"
        assert json.loads(d_stdout)["drained"] is True
    finally:
        if daemon_proc.poll() is None:
            daemon_proc.kill()
            daemon_proc.wait(timeout=5.0)

    # 5. `db backup --json` produces integrity-checked default backup & enforces overwrite/guards
    with RuntimeStore(runtime_db_path(repo)) as store:
        store.append_event("cli.backup.test", "persisted for backup")

    default_bak = cli_runner.invoke(app, ["db", "backup", *p_args, "--json"])
    assert default_bak.exit_code == 0, default_bak.stdout
    default_bak_data = json.loads(default_bak.stdout)
    assert default_bak_data["ok"] is True
    assert default_bak_data["integrity_ok"] is True
    assert default_bak_data["size_bytes"] > 0
    default_bak_path = Path(default_bak_data["backup_path"])
    assert default_bak_path.is_file()
    assert default_bak_path.parent == (state_dir / "backups").resolve()
    assert default_bak_path.name.startswith("runtime-") and default_bak_path.name.endswith(".db")

    conn = sqlite3.connect(str(default_bak_path))
    try:
        assert conn.execute("PRAGMA integrity_check;").fetchall() == [("ok",)]
        msgs = [r[0] for r in conn.execute("SELECT message FROM events").fetchall()]
        assert "persisted for backup" in msgs
    finally:
        conn.close()

    explicit_out = tmp_path / "custom-backup.db"
    first_custom = cli_runner.invoke(
        app, ["db", "backup", "--output", str(explicit_out), *p_args, "--json"]
    )
    assert first_custom.exit_code == 0, first_custom.stdout
    assert explicit_out.is_file()

    # Refuses occupied destination without --overwrite, succeeds with --overwrite
    occupied = cli_runner.invoke(
        app, ["db", "backup", "--output", str(explicit_out), *p_args, "--json"]
    )
    assert occupied.exit_code == 1
    assert "already exists" in json.loads(occupied.stdout)["error"]

    overwritten = cli_runner.invoke(
        app, ["db", "backup", "--output", str(explicit_out), "--overwrite", *p_args, "--json"]
    )
    assert overwritten.exit_code == 0, overwritten.stdout
    assert json.loads(overwritten.stdout)["integrity_ok"] is True

    # Rejects -wal sidecar target
    bad_sidecar = cli_runner.invoke(
        app, ["db", "backup", "--output", str(tmp_path / "bad.db-wal"), *p_args, "--json"]
    )
    assert bad_sidecar.exit_code == 1
    assert "sidecar" in json.loads(bad_sidecar.stdout)["error"]


def test_cli_doctor_surfaces_probed_runner_capabilities_and_readiness(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`forgecruise doctor --json` and table mode surface probed Codex/Agy capabilities cleanly."""
    import os

    from forgecruise.detect import clear_runner_capability_cache

    clear_runner_capability_cache()
    repo = git_repo_factory(tmp_path / "doctor-caps-repo")
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()

    fake_codex = bin_dir / "codex"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('codex-cli 0.178.0')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:] == ['exec', '--help']:\n"
        "    print(\n"
        "        '--sandbox workspace-write read-only --approve-for-me '\n"
        "        '--ephemeral --ignore-rules'\n"
        "    )\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    fake_agy = bin_dir / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('1.6.4 [beta]')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:] == ['--help']:\n"
        "    print('--dangerously-skip-permissions --sandbox')\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    save_config(
        repo,
        ProjectConfig(
            project_name="caps-demo",
            default_branch="main",
            runner=RunnerKind.CODEX,
            host=HostKind.LOCAL,
        ),
    )

    doc_json = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert doc_json.exit_code == 0, doc_json.stdout
    data = json.loads(doc_json.stdout)
    assert data["ok"] is True
    caps = data["runner_capabilities"]
    assert set(caps.keys()) == {"codex", "antigravity"}
    assert caps["codex"]["binary"] == str(fake_codex.resolve())
    assert caps["codex"]["version"] == "codex-cli 0.178.0"
    assert caps["codex"]["available"] is True
    assert caps["codex"]["coding_flags"] == [
        "--approve-for-me",
        "--ephemeral",
    ]
    assert caps["codex"]["review_flags"] == [
        "--sandbox",
        "read-only",
        "--ephemeral",
        "--ignore-rules",
    ]
    assert caps["codex"]["supports_readonly_review"] is True
    assert caps["codex"]["requires_explicit_consent"] is False
    assert caps["codex"]["error"] is None

    assert caps["antigravity"]["binary"] == str(fake_agy.resolve())
    assert caps["antigravity"]["version"] == "1.6.4 [beta]"
    assert caps["antigravity"]["available"] is True
    assert caps["antigravity"]["supports_readonly_review"] is True
    assert caps["antigravity"]["requires_explicit_consent"] is True

    doc_table = cli_runner.invoke(app, ["doctor", "--path", str(repo)], env={"COLUMNS": "180"})
    assert doc_table.exit_code == 0, doc_table.stdout
    assert "codex-cli 0.178.0" in doc_table.stdout
    assert "explicit-consent" in doc_table.stdout

    # Unsupported Codex flags fail doctor cleanly (exit 1) with redacted capability error
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('codex-cli 0.999.0')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:] == ['exec', '--help']:\n"
        "    print('ghp_SecretTokenInHelp1234567890 --json')\n"
        "    sys.exit(2)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    bad_doc = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert bad_doc.exit_code == 1, bad_doc.stdout
    assert "ghp_SecretTokenInHelp1234567890" not in bad_doc.stdout
    bad_data = json.loads(bad_doc.stdout)
    assert bad_data["ok"] is False
    assert bad_data["runner_capabilities"]["codex"]["available"] is False
    assert bad_data["runner_capabilities"]["codex"]["error"] is not None
    assert "[REDACTED]" in bad_data["runner_capabilities"]["codex"]["error"]


def test_cli_doctor_table_binary_path_sanitization_unverified_and_partial_codex(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`forgecruise doctor` shows sanitized binary paths, unverified fallback, and partial Codex."""
    import os

    import forgecruise.doctor as doctor_mod
    from forgecruise.detect import RunnerCapabilities, clear_runner_capability_cache

    clear_runner_capability_cache()
    repo = git_repo_factory(tmp_path / "doctor-diag-repo")

    secret_token = "ghp_" + "DoctorPathToken12345"
    weird_bin_dir = tmp_path / f"bin_[bold red]_\x1b\t_{secret_token}"
    weird_bin_dir.mkdir()
    unused_sentinel_dir = tmp_path / "unused_path_entry_sentinel_dir"
    unused_sentinel_dir.mkdir()

    fake_codex = weird_bin_dir / "codex"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('codex-cli 0.178.0')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:] == ['exec', '--help']:\n"
        "    print('--sandbox read-only workspace-write --approve-for-me --ephemeral')\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    fake_agy = weird_bin_dir / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('1.5.26')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:] == ['--help']:\n"
        "    print('--dangerously-skip-permissions --sandbox')\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    monkeypatch.setenv(
        "PATH",
        f"{weird_bin_dir}{os.pathsep}{unused_sentinel_dir}{os.pathsep}{os.environ.get('PATH', '')}",
    )

    save_config(
        repo,
        ProjectConfig(
            project_name="diag-demo",
            default_branch="main",
            runner=RunnerKind.CODEX,
            host=HostKind.LOCAL,
        ),
    )

    # 1. Resolved binary path in human table: redacted, control chars neutralized, single-escaped.
    ok_table = cli_runner.invoke(app, ["doctor", "--path", str(repo)], env={"COLUMNS": "400"})
    assert ok_table.exit_code == 0, ok_table.stdout
    assert secret_token not in ok_table.stdout
    assert "unused_path_entry_sentinel_dir" not in ok_table.stdout
    assert "bin_[bold red]_??_[REDACTED]/codex" in ok_table.stdout
    assert r"\[bold red]" not in ok_table.stdout
    assert r"\[REDACTED]" not in ok_table.stdout
    assert "\x1b" not in ok_table.stdout
    assert "\t" not in ok_table.stdout
    assert "1.5.26" in ok_table.stdout
    assert "agy 1.6.x" in ok_table.stdout
    assert "PATH" in ok_table.stdout

    expected_cap_keys = {
        "runner",
        "binary",
        "version",
        "available",
        "coding_flags",
        "review_flags",
        "supports_readonly_review",
        "requires_explicit_consent",
        "error",
    }
    ok_json = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert ok_json.exit_code == 0, ok_json.stdout
    assert secret_token not in ok_json.stdout
    ok_data = json.loads(ok_json.stdout)
    baseline_top_keys = set(ok_data.keys())
    assert ok_data["ok"] is True
    assert ok_data["codex_available"] is True
    assert ok_data["antigravity_available"] is True
    assert set(ok_data["runner_capabilities"]["codex"].keys()) == expected_cap_keys
    assert set(ok_data["runner_capabilities"]["antigravity"].keys()) == expected_cap_keys
    assert "[REDACTED]" in ok_data["runner_capabilities"]["codex"]["binary"]

    # 2. Partial review-only Codex 0.174.0 (missing expected --full-auto, supports read-only).
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('codex-cli 0.174.0')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:] == ['exec', '--help']:\n"
        "    print('--sandbox read-only workspace-write --approve-for-me')\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    partial_table = cli_runner.invoke(app, ["doctor", "--path", str(repo)], env={"COLUMNS": "400"})
    assert partial_table.exit_code == 1, partial_table.stdout
    assert "Partial (" in partial_table.stdout
    assert "codex-cli 0.174.0" in partial_table.stdout
    assert "coding=unavailable; review=ready" in partial_table.stdout
    assert "expected --full-auto" in partial_table.stdout
    assert "0.178+" in partial_table.stdout
    assert "PATH" in partial_table.stdout

    partial_json = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert partial_json.exit_code == 1, partial_json.stdout
    partial_data = json.loads(partial_json.stdout)
    assert set(partial_data.keys()) == baseline_top_keys
    assert partial_data["ok"] is False
    assert partial_data["codex_available"] is True
    assert partial_data["runner_capabilities"]["codex"]["available"] is False
    assert partial_data["runner_capabilities"]["codex"]["supports_readonly_review"] is True

    # Role readiness gate preserved: mock coding + codex read-only review exits 0.
    save_config(
        repo,
        ProjectConfig(
            project_name="diag-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            review_runner=RunnerKind.CODEX,
            host=HostKind.LOCAL,
        ),
    )
    review_only_json = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert review_only_json.exit_code == 0, review_only_json.stdout
    review_only_data = json.loads(review_only_json.stdout)
    assert set(review_only_data.keys()) == baseline_top_keys
    assert review_only_data["ok"] is True

    # 3. Binary discovered on PATH without probe data (`binary=None`) -> `Found (unverified)`.
    monkeypatch.setattr(
        doctor_mod,
        "probe_runner_capabilities",
        lambda kind, *, binary=None, bypass_cache=False: RunnerCapabilities(
            runner=kind.value if isinstance(kind, RunnerKind) else str(kind),
            binary=None,
            requires_explicit_consent=(kind == RunnerKind.ANTIGRAVITY),
        ),
    )
    unverified_table = cli_runner.invoke(
        app, ["doctor", "--path", str(repo)], env={"COLUMNS": "240"}
    )
    assert unverified_table.exit_code == 0, unverified_table.stdout
    for row_label in ("Antigravity CLI (agy)", "Codex CLI (codex)"):
        matching_rows = [line for line in unverified_table.stdout.splitlines() if row_label in line]
        assert len(matching_rows) == 1, unverified_table.stdout
        row = matching_rows[0]
        assert "Found (unverified)" in row
        assert "Available" not in row
        assert "Optional (not found)" not in row


def test_cli_progressive_help_preserves_existing_l1_l4_and_review_json_contract(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """Progressive `--help` groups L0/L1-L2/L3-L4 cleanly while keeping `review` intact."""
    from forgecruise.workspace import GitWorktreeSandbox

    help_res = cli_runner.invoke(app, ["--help"], env={"COLUMNS": "140"})
    assert help_res.exit_code == 0, help_res.stdout
    for panel in (
        "Core Solo (Zero-Config)",
        "Spec & Quality Workflow (L1–L2)",
        "Multi-Project & Team (L3–L4)",
    ):
        assert panel in help_res.stdout

    repo = git_repo_factory(tmp_path / "review-regression-repo")
    p_args = ["--path", str(repo)]
    assert cli_runner.invoke(app, ["init", *p_args, "--json"]).exit_code == 0

    spec_res = cli_runner.invoke(
        app,
        [
            "spec",
            "new",
            "fix",
            "keep-review-contract",
            "--allowed-path",
            "app/",
            *p_args,
            "--json",
        ],
    )
    assert spec_res.exit_code == 0, spec_res.stdout
    spec_id = json.loads(spec_res.stdout)["id"]

    sandbox = GitWorktreeSandbox(repo, protected_paths=[])
    wt_dir, _base_sha = sandbox.prepare_worktree(spec_id, f"fc/{spec_id}-regression", "main")
    (wt_dir / "app" / "service.py").write_text(
        'def greet(name: str) -> str:\n    return f"hi {name}"\n',
        encoding="utf-8",
    )
    sandbox.commit_all(wt_dir, "fix: update greeting")

    rev_res = cli_runner.invoke(
        app,
        ["review", spec_id, "--worktree", str(wt_dir), *p_args, "--json"],
    )
    assert rev_res.exit_code == 0, rev_res.stdout
    rev_data = json.loads(rev_res.stdout)
    assert rev_data["ok"] is True
    assert rev_data["passed"] is True
    assert rev_data["spec_id"] == spec_id
    assert rev_data["round"] == 0
    assert rev_data["completion_status"] == "complete"
    assert rev_data["worktree"] == str(wt_dir.resolve())


def test_cli_doctor_council_readiness_matrix(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`forgecruise doctor` reports Council readiness cleanly without masking required runners."""
    import os
    import shutil

    from forgecruise.config import CouncilMemberConfig, CouncilPolicyConfig, ReviewPolicyConfig
    from forgecruise.detect import clear_runner_capability_cache

    clear_runner_capability_cache()
    repo = git_repo_factory(tmp_path / "doctor-council-repo")
    bin_dir = tmp_path / "council-bin"
    bin_dir.mkdir()

    fake_agy = bin_dir / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('1.6.5')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:] == ['--help']:\n"
        "    print('--dangerously-skip-permissions --sandbox')\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    # Ensure PATH has git + fake agy, and NO codex
    real_which = shutil.which
    git_dir = str(Path(real_which("git") or "/usr/bin/git").parent)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{git_dir}")
    monkeypatch.setattr(
        "forgecruise.doctor.shutil.which",
        lambda name: (
            str(fake_agy) if name == "agy" else (None if name == "codex" else real_which(name))
        ),
    )

    # 1. Inapplicable Council: mode="auto" on MockRunner with empty members -> exit 0, inapplicable
    save_config(
        repo,
        ProjectConfig(
            project_name="c-mock",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
        ),
    )
    res_mock = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_mock.exit_code == 0, res_mock.stdout
    data_mock = json.loads(res_mock.stdout)
    assert data_mock["ok"] is True
    assert data_mock["council_ok"] is True
    assert data_mock["council_readiness"]["applicable"] is False
    assert data_mock["council_readiness"]["status"] == "inapplicable"

    # 2. Healthy single CLI (agy) without required peer -> exit 0, status=ready
    save_config(
        repo,
        ProjectConfig(
            project_name="c-single",
            default_branch="main",
            runner=RunnerKind.ANTIGRAVITY,
            host=HostKind.LOCAL,
        ),
    )
    res_single = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_single.exit_code == 0, res_single.stdout
    data_single = json.loads(res_single.stdout)
    assert data_single["ok"] is True
    assert data_single["council_readiness"]["status"] == "ready"

    # 3. Degraded peer_runner warning: agy primary + [agy, codex], codex missing -> exit 0 + WARN
    save_config(
        repo,
        ProjectConfig(
            project_name="c-degraded",
            default_branch="main",
            runner=RunnerKind.ANTIGRAVITY,
            host=HostKind.LOCAL,
            review_policy=ReviewPolicyConfig(
                council=CouncilPolicyConfig(
                    mode="blocking",
                    seats=2,
                    unavailable_seat_policy="peer_runner",
                    members=[
                        CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY, model="Gemini Neon"),
                        CouncilMemberConfig(runner=RunnerKind.CODEX, model="gpt-6.3-astra"),
                    ],
                )
            ),
        ),
    )
    res_deg = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_deg.exit_code == 0, res_deg.stdout
    data_deg = json.loads(res_deg.stdout)
    assert data_deg["ok"] is True
    assert data_deg["council_ok"] is True
    assert data_deg["council_readiness"]["status"] == "degraded"
    assert data_deg["council_readiness"]["degraded"] is True
    assert "peer_runner" in (data_deg["council_readiness"]["warning"] or "")

    res_deg_table = cli_runner.invoke(app, ["doctor", "--path", str(repo)], env={"COLUMNS": "140"})
    assert res_deg_table.exit_code == 0, res_deg_table.stdout
    assert "Council Review" in res_deg_table.stdout
    assert "WARN" in res_deg_table.stdout

    # 4. Degraded Council warning MUST NEVER mask an independently required missing runner
    save_config(
        repo,
        ProjectConfig(
            project_name="c-no-mask",
            default_branch="main",
            runner=RunnerKind.CODEX,
            host=HostKind.LOCAL,
            review_policy=ReviewPolicyConfig(
                council=CouncilPolicyConfig(
                    mode="blocking",
                    seats=2,
                    unavailable_seat_policy="peer_runner",
                    members=[
                        CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY, model="Gemini Neon"),
                        CouncilMemberConfig(runner=RunnerKind.CODEX, model="gpt-6.3-astra"),
                    ],
                )
            ),
        ),
    )
    res_mask = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_mask.exit_code == 1, res_mask.stdout
    data_mask = json.loads(res_mask.stdout)
    assert data_mask["ok"] is False
    assert data_mask["council_readiness"]["status"] == "degraded"

    # 5. fail_closed with missing Council member -> exit 1, council_ok=False, table FAIL
    save_config(
        repo,
        ProjectConfig(
            project_name="c-fail-closed",
            default_branch="main",
            runner=RunnerKind.ANTIGRAVITY,
            host=HostKind.LOCAL,
            review_policy=ReviewPolicyConfig(
                council=CouncilPolicyConfig(
                    mode="blocking",
                    seats=2,
                    unavailable_seat_policy="fail_closed",
                    members=[
                        CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY, model="Gemini Neon"),
                        CouncilMemberConfig(runner=RunnerKind.CODEX, model="gpt-6.3-astra"),
                    ],
                )
            ),
        ),
    )
    res_fc = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert res_fc.exit_code == 1, res_fc.stdout
    data_fc = json.loads(res_fc.stdout)
    assert data_fc["ok"] is False
    assert data_fc["council_ok"] is False
    assert data_fc["council_readiness"]["status"] == "unavailable"

    res_fc_table = cli_runner.invoke(app, ["doctor", "--path", str(repo)], env={"COLUMNS": "140"})
    assert res_fc_table.exit_code == 1
    assert "FAIL" in res_fc_table.stdout


def test_cli_daemon_webhook_listen_fail_closed_and_notifier_scope(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run daemon` enforces fail-closed `--webhook-listen` and only dispatches in daemon mode."""
    import yaml
    from forgecruise.config import local_overrides_path
    from forgecruise.models import SpecKind, SpecStatus
    from forgecruise.specs import FilesystemSpecStore

    repo = git_repo_factory(tmp_path / "daemon-wh-repo")
    save_config(
        repo,
        ProjectConfig(
            project_name="wh-demo",
            default_branch="main",
            protected_branches=["main"],
            protected_paths=[".github/", ".forgecruise/"],
            default_verify_cmd=f"{sys.executable} -c 'print(1)'",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
        ),
    )

    events_log = tmp_path / "notif_events.jsonl"
    sink_script = tmp_path / "record_notif.py"
    sink_script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "line = sys.stdin.read().strip()\n"
        "if line:\n"
        f"    with open({str(events_log)!r}, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(line + '\\n')\n",
        encoding="utf-8",
    )
    sink_script.chmod(0o755)

    # 1. `--webhook-listen` without local.yaml webhook_trigger fails closed (exit 2)
    no_cfg = cli_runner.invoke(
        app,
        [
            "run",
            "daemon",
            "--path",
            str(repo),
            "--max-cycles",
            "1",
            "--webhook-listen",
            "127.0.0.1:0",
            "--json",
        ],
    )
    assert no_cfg.exit_code == 2
    assert "webhook_trigger" in json.loads(no_cfg.stdout)["error"]

    # 2. Configure local.yaml notifications + webhook_trigger; missing env secret fails closed
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "notifications": {
                    "enabled": True,
                    "sinks": [{"type": "command", "argv": [str(sink_script)]}],
                },
                "webhook_trigger": {
                    "enabled": True,
                    "provider": "github",
                    "secret_env": "FC_CLI_WH_SECRET",
                    "bind_host": "127.0.0.1",
                    "bind_port": 0,
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("FC_CLI_WH_SECRET", raising=False)
    no_secret = cli_runner.invoke(
        app,
        ["run", "daemon", "--path", str(repo), "--max-cycles", "1", "--json"],
    )
    assert no_secret.exit_code == 2
    assert "FC_CLI_WH_SECRET" in json.loads(no_secret.stdout)["error"]

    # 3. Standalone `run once` rejects `--webhook-listen` and does NOT dispatch notifications
    bad_once = cli_runner.invoke(
        app,
        ["run", "once", "--path", str(repo), "--webhook-listen", "127.0.0.1:0"],
    )
    assert bad_once.exit_code != 0

    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="oneshot-no-notify",
        title="One-shot spec",
        spec_review=False,
        allowed_paths=["app.py"],
    )
    spec_store.set_status(s1.id, SpecStatus.READY)
    once_res = cli_runner.invoke(app, ["run", "once", "--path", str(repo), "--json"])
    assert once_res.exit_code == 0, once_res.stdout
    assert not events_log.exists()

    # 4. Daemon with secret env set starts webhook listener, executes spec, dispatches notification
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="daemon-notified",
        title="Daemon spec",
        spec_review=False,
        allowed_paths=["app.py"],
    )
    spec_store.set_status(s2.id, SpecStatus.READY)
    monkeypatch.setenv("FC_CLI_WH_SECRET", "cli-test-secret")
    daemon_res = cli_runner.invoke(
        app,
        [
            "run",
            "daemon",
            "--path",
            str(repo),
            "--interval",
            "0.2",
            "--max-cycles",
            "1",
            "--webhook-listen",
            "127.0.0.1:0",
            "--json",
        ],
    )
    assert daemon_res.exit_code == 0, daemon_res.stdout
    assert json.loads(daemon_res.stdout)["ok"] is True
    assert events_log.is_file()
    recorded = [json.loads(line) for line in events_log.read_text(encoding="utf-8").splitlines()]
    assert any(ev["spec_id"] == s2.id and ev["event_type"] == "run.needs_human" for ev in recorded)

    # 5. Multi-project `--all-projects` daemon enforces fail-closed `--webhook-listen` and
    # dispatches workspace-scoped notifications without disturbing per-project scope
    ws = tmp_path / "ws-wh-all"
    ws_init = cli_runner.invoke(app, ["workspace", "init", "--path", str(ws), "--json"])
    assert ws_init.exit_code == 0, ws_init.stdout
    proj_repo = git_repo_factory(tmp_path / "ws-proj-repo")
    proj_add = cli_runner.invoke(
        app,
        [
            "project",
            "add",
            "svc",
            "--repo-path",
            str(proj_repo),
            "--verify-cmd",
            f"{sys.executable} -c 'print(1)'",
            "--path",
            str(ws),
            "--json",
        ],
    )
    assert proj_add.exit_code == 0, proj_add.stdout

    ws_no_cfg = cli_runner.invoke(
        app,
        [
            "run",
            "daemon",
            "--all-projects",
            "--path",
            str(ws),
            "--max-cycles",
            "1",
            "--webhook-listen",
            "127.0.0.1:0",
            "--json",
        ],
    )
    assert ws_no_cfg.exit_code == 2
    assert "webhook_trigger" in json.loads(ws_no_cfg.stdout)["error"]

    ws_events_log = tmp_path / "ws_notif_events.jsonl"
    ws_sink = tmp_path / "ws_record_notif.py"
    ws_sink.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "line = sys.stdin.read().strip()\n"
        "if line:\n"
        f"    with open({str(ws_events_log)!r}, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(line + '\\n')\n",
        encoding="utf-8",
    )
    ws_sink.chmod(0o755)
    local_overrides_path(ws).write_text(
        yaml.safe_dump(
            {
                "notifications": {
                    "enabled": True,
                    "sinks": [{"type": "command", "argv": [str(ws_sink)]}],
                },
                "webhook_trigger": {
                    "enabled": True,
                    "provider": "gitlab",
                    "secret_env": "FC_CLI_WS_WH_SECRET",
                    "bind_host": "127.0.0.1",
                    "bind_port": 0,
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("FC_CLI_WS_WH_SECRET", raising=False)
    ws_no_sec = cli_runner.invoke(
        app,
        ["run", "daemon", "--all-projects", "--path", str(ws), "--max-cycles", "1", "--json"],
    )
    assert ws_no_sec.exit_code == 2
    assert "FC_CLI_WS_WH_SECRET" in json.loads(ws_no_sec.stdout)["error"]

    ws_spec_store = FilesystemSpecStore(ws / "projects" / "svc" / "specs", repo_root=ws)
    ws_spec = ws_spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="ws-daemon-notified",
        title="Workspace daemon spec",
        spec_review=False,
        allowed_paths=["app.py"],
    )
    ws_spec_store.set_status(ws_spec.id, SpecStatus.READY)
    monkeypatch.setenv("FC_CLI_WS_WH_SECRET", "ws-secret")
    ws_ok = cli_runner.invoke(
        app,
        [
            "run",
            "daemon",
            "--all-projects",
            "--path",
            str(ws),
            "--interval",
            "0.2",
            "--max-cycles",
            "1",
            "--json",
        ],
    )
    assert ws_ok.exit_code == 0, ws_ok.stdout
    assert ws_events_log.is_file()
    ws_recorded = [
        json.loads(line) for line in ws_events_log.read_text(encoding="utf-8").splitlines()
    ]
    assert any(
        ev["project_id"] == "svc"
        and ev["spec_id"] == ws_spec.id
        and ev["event_type"] == "run.needs_human"
        for ev in ws_recorded
    )


def test_cli_verify_and_doctor_host_vs_docker_run(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """End-to-end CLI tests for `forgecruise verify` and `doctor --json` under host & docker_run."""
    import subprocess

    import yaml
    from forgecruise.config import (
        VerifyExecutorConfig,
        VerifyExecutorMode,
        local_overrides_path,
    )
    from forgecruise.models import SpecKind, SpecStatus
    from forgecruise.specs import FilesystemSpecStore

    repo = git_repo_factory(tmp_path / "cli-docker-repo")
    save_config(
        repo,
        ProjectConfig(
            project_name="cli-docker-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            default_verify_cmd="echo host-verify-ok",
        ),
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="docker-verify-cli",
        title="Docker verify CLI",
        allowed_paths=["app.py"],
    )
    spec_store.set_status(spec.id, SpecStatus.READY)

    # 1. Host mode: doctor --json reports mode=host without probing Docker; verify runs on host
    doc_host = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert doc_host.exit_code == 0, doc_host.stdout
    doc_host_data = json.loads(doc_host.stdout)
    assert doc_host_data["ok"] is True
    assert doc_host_data["verify_executor_ok"] is True
    assert doc_host_data["verify_executor"]["mode"] == "host"
    assert doc_host_data["verify_executor"]["docker_checked"] is False

    wt_dir = tmp_path / "wt-cli-docker"
    subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-b",
            "fc/FEAT-001",
            str(wt_dir),
            "main",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    ver_host = cli_runner.invoke(
        app,
        ["verify", spec.id, "--worktree", str(wt_dir), "--path", str(repo), "--json"],
    )
    assert ver_host.exit_code == 0, ver_host.stdout
    ver_host_data = json.loads(ver_host.stdout)
    assert ver_host_data["ok"] is True
    assert ver_host_data["verify_executor_mode"] == "host"
    assert "host-verify-ok" in ver_host_data["stdout"]

    # 2. docker_run mode with real executable fake docker binary
    image_id = "sha256:" + "d" * 64
    pinned_image = f"ghcr.io/example/cli-verify@{image_id}"
    record_file = tmp_path / "docker-argv.json"
    fake_docker = tmp_path / "fake-docker-cli"
    fake_docker.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args[:1] == ['version']:\n"
        "    print('28.2.0')\n"
        "    sys.exit(0)\n"
        "if args[:2] == ['image', 'inspect']:\n"
        f"    if args[-1] == {pinned_image!r}:\n"
        f"        print({image_id!r})\n"
        "        sys.exit(0)\n"
        "    sys.stderr.write('Error: No such image\\n')\n"
        "    sys.exit(1)\n"
        "if args[:1] == ['run']:\n"
        "    env_idx = args.index('--env-file') + 1\n"
        "    env_lines = pathlib.Path(args[env_idx]).read_text(encoding='utf-8').splitlines()\n"
        f"    pathlib.Path({str(record_file)!r}).write_text(\n"
        "        json.dumps({'args': args, 'env_lines': env_lines}), encoding='utf-8'\n"
        "    )\n"
        "    print('docker-run-verify-ok')\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    wt_root = tmp_path / "local-wt-root"
    wt_root.mkdir()
    save_config(
        repo,
        ProjectConfig(
            project_name="cli-docker-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            default_verify_cmd="echo container-cmd",
            verify_executor=VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=pinned_image,
            ),
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "worktree_root": str(wt_root),
                "verify_executor": {"docker_bin": str(fake_docker)},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    doc_docker = cli_runner.invoke(app, ["doctor", "--path", str(repo), "--json"])
    assert doc_docker.exit_code == 0, doc_docker.stdout
    doc_docker_data = json.loads(doc_docker.stdout)
    assert doc_docker_data["ok"] is True
    assert doc_docker_data["verify_executor_ok"] is True
    ve = doc_docker_data["verify_executor"]
    assert ve["mode"] == "docker_run"
    assert ve["daemon_reachable"] is True
    assert ve["docker_server_version"] == "28.2.0"
    assert ve["image_present"] is True
    assert ve["image_id"] == image_id
    assert ve["image_digest_pinned"] is True
    assert ve["worktree_root_ok"] is True

    ver_docker = cli_runner.invoke(
        app,
        ["verify", spec.id, "--worktree", str(wt_dir), "--path", str(repo), "--json"],
    )
    assert ver_docker.exit_code == 0, ver_docker.stdout
    ver_docker_data = json.loads(ver_docker.stdout)
    assert ver_docker_data["ok"] is True
    assert ver_docker_data["verify_executor_mode"] == "docker_run"
    assert "docker-run-verify-ok" in ver_docker_data["stdout"]

    recorded = json.loads(record_file.read_text(encoding="utf-8"))
    assert "--pull=never" in recorded["args"]
    assert "--cap-drop=ALL" in recorded["args"]
    assert image_id in recorded["args"]
    assert "FORGECRUISE_VERIFY_EXECUTOR=docker_run" in recorded["env_lines"]
    assert "FORGECRUISE_WORKTREE_DIR=/work" in recorded["env_lines"]

    # Dirty worktree fails closed under docker_run via CLI `verify`
    (wt_dir / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    ver_dirty = cli_runner.invoke(
        app,
        ["verify", spec.id, "--worktree", str(wt_dir), "--path", str(repo), "--json"],
    )
    assert ver_dirty.exit_code == 1
    assert "clean committed Git checkout" in json.loads(ver_dirty.stdout)["error"]


def test_cli_claim_applies_lesson_policy_and_handoff_preserves_provenance(
    tmp_path: Path,
) -> None:
    """FEAT-069: `spec claim` obeys lesson_policy; `pr handoff` never re-selects lessons."""
    import subprocess

    from forgecruise.config import HandoffMode, LessonPolicyConfig
    from forgecruise.handoff import GitStateChannel
    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.models import Lesson, LessonPriority, LessonStatus, SpecKind
    from forgecruise.specs import FilesystemSpecStore

    cli_runner = CliRunner()
    git_cmd = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]
    repo = tmp_path / "claim-handoff-repo"
    repo.mkdir()
    subprocess.run([*git_cmd, "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run([*git_cmd, "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run([*git_cmd, "config", "user.email", "t@example.com"], cwd=repo, check=True)
    (repo / "app").mkdir()
    (repo / "app" / "core.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run([*git_cmd, "add", "."], cwd=repo, check=True)
    subprocess.run([*git_cmd, "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run([*git_cmd, "branch", "feat/dev"], cwd=repo, check=True)

    save_config(
        repo,
        ProjectConfig(
            project_name="claim-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            handoff_mode=HandoffMode.GIT_STATE,
            default_verify_cmd="true",
            lesson_policy=LessonPolicyConfig(max_injected_lessons=1, max_injected_bytes=6144),
        ),
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    spec1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="claimed-fix",
        title="Claimed fix",
        target_branch="feat/dev",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec1.id)

    lesson_store = FilesystemLessonStore(repo / "specs" / "lessons")
    lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Core rule",
            status=LessonStatus.ACTIVE,
            priority=LessonPriority.CORE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Editing app",
            guidance="Core rule guidance.",
        )
    )
    lesson_store.save_lesson(
        Lesson(
            id="LES-002",
            title="Lower priority rule",
            status=LessonStatus.ACTIVE,
            priority=LessonPriority.LOW,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Editing app",
            guidance="Low rule guidance.",
        )
    )

    claim_res = cli_runner.invoke(app, ["spec", "claim", spec1.id, "--path", str(repo), "--json"])
    assert claim_res.exit_code == 0, claim_res.stdout
    claim_data = json.loads(claim_res.stdout)
    # Policy max_injected_lessons=1 selects ONLY LES-001 (CORE).
    assert [item["id"] for item in claim_data["lessons"]] == ["LES-001"]
    assert claim_data["envelope"]["lessons_used"] == ["LES-001"]

    # Activate LES-003 AFTER claim; handoff preserves claim provenance without re-selecting.
    lesson_store.save_lesson(
        Lesson(
            id="LES-003",
            title="Post-claim rule",
            status=LessonStatus.ACTIVE,
            priority=LessonPriority.CORE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Editing app",
            guidance="Added after claim.",
        )
    )
    lesson_store.deprecate_lesson("LES-001")

    wt1 = tmp_path / "wt1"
    subprocess.run(
        [*git_cmd, "worktree", "add", "-B", claim_data["branch_name"], str(wt1), "feat/dev"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    base_sha = subprocess.run(
        [*git_cmd, "rev-parse", "HEAD"], cwd=wt1, check=True, capture_output=True, text=True
    ).stdout.strip()
    (wt1 / "app" / "core.py").write_text("X = 2\n", encoding="utf-8")

    ho1 = cli_runner.invoke(
        app,
        [
            "pr",
            "handoff",
            spec1.id,
            "--worktree",
            str(wt1),
            "--base-sha",
            base_sha,
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert ho1.exit_code == 0, ho1.stdout
    ho1_data = json.loads(ho1.stdout)
    assert ho1_data["envelope"]["lessons_used"] == ["LES-001"]

    # Unclaimed spec handoff MUST leave lessons_used=[] instead of fabricating from LessonInjector!
    spec2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="unclaimed-fix",
        title="Unclaimed fix",
        target_branch="feat/dev",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec2.id)
    wt2 = tmp_path / "wt2"
    subprocess.run(
        [*git_cmd, "worktree", "add", "-B", f"fc/{spec2.id}-{spec2.slug}", str(wt2), "feat/dev"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (wt2 / "app" / "core.py").write_text("X = 3\n", encoding="utf-8")
    ho2 = cli_runner.invoke(
        app,
        [
            "pr",
            "handoff",
            spec2.id,
            "--worktree",
            str(wt2),
            "--base-sha",
            base_sha,
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert ho2.exit_code == 0, ho2.stdout
    assert json.loads(ho2.stdout)["envelope"]["lessons_used"] == []
    channel = GitStateChannel(repo, single_repo=True)
    env2 = channel.get_envelope(None, spec2.id)
    assert env2 is not None and env2.lessons_used == []


def test_cli_lesson_lifecycle_stats_audit_and_mutations(
    temp_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FEAT-070: End-to-end lesson stats, audit, deprecate, validate, promote, and supersede."""
    import subprocess

    from forgecruise.config import LessonPolicyConfig, load_config, save_config
    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.models import (
        FindingSeverity,
        Lesson,
        LessonPriority,
        LessonStatus,
        ReviewFinding,
        RunPhase,
        RunRecord,
        SpecKind,
        StepKind,
        StepStatus,
        TimelineStep,
    )
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.store import RuntimeStore

    cfg = load_config(temp_repo)
    save_config(
        temp_repo,
        cfg.model_copy(
            update={
                "lesson_policy": LessonPolicyConfig(
                    max_injected_lessons=1,
                    max_injected_bytes=6144,
                    ineffective_min_injections=1,
                    graduation_min_injections=2,
                )
            }
        ),
    )

    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="lesson-cli-check",
        title="Exercise lesson CLI",
        target_branch="main",
        allowed_paths=["app/"],
    )

    lesson_store = FilesystemLessonStore(temp_repo / "specs" / "lessons")
    lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Guard app core",
            status=LessonStatus.ACTIVE,
            priority=LessonPriority.CORE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Editing app/",
            guidance="Keep app deterministic.",
            target_categories=["security"],
            created_at="2026-12-01T00:00:00Z",
        )
    )
    lesson_store.save_lesson(
        Lesson(
            id="LES-002",
            title="Missing glob rule",
            status=LessonStatus.ACTIVE,
            priority=LessonPriority.LOW,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**", "nonexistent/dir/**"],
            cue="Editing missing dir",
            guidance="Avoid dead paths.",
            created_at="2026-12-01T00:00:00Z",
        )
    )
    lesson_store.save_lesson(
        Lesson(
            id="LES-003",
            title="Replacement unified rule",
            status=LessonStatus.CANDIDATE,
            priority=LessonPriority.NORMAL,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Unified cue",
            guidance="Unified guidance.",
            created_at="2026-12-02T00:00:00Z",
        )
    )

    p_args = ["--path", str(temp_repo)]

    # 1. `lesson stats` works read-only even when runtime.db does not exist yet (no DB created!)
    runtime_db = temp_repo / ".forgecruise" / "state" / "runtime.db"
    assert not runtime_db.exists()
    with monkeypatch.context() as mp:
        mp.setattr(
            subprocess,
            "run",
            lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("lesson stats must never invoke git subprocesses")
            ),
        )
        missing_stats = cli_runner.invoke(app, ["lesson", "stats", *p_args, "--json"])
    assert missing_stats.exit_code == 0, missing_stats.stdout
    assert not runtime_db.exists()
    missing_payload = json.loads(missing_stats.stdout)
    assert len(missing_payload) == 3
    assert all(item["evidence_scope"] == "unavailable" for item in missing_payload)

    # Seed runtime DB with an injection + recurrence for LES-001
    with RuntimeStore(runtime_db) as store:
        store.create_run(
            RunRecord(
                id="run-001",
                spec_id=spec.id,
                phase=RunPhase.MERGED,
                branch_name="fc/FIX-001",
                target_branch="main",
                changed_files=["app/core.py"],
                lessons_used=["LES-001"],
                started_at="2026-12-10T00:00:00Z",
            )
        )
        store.add_step(
            TimelineStep(
                id="st-1",
                run_id="run-001",
                seq=1,
                round_num=0,
                kind=StepKind.CODING,
                status=StepStatus.PASSED,
                summary="coding",
                lessons_injected=["LES-001"],
                started_at="2026-12-10T00:01:00Z",
            )
        )
        store.add_step(
            TimelineStep(
                id="st-2",
                run_id="run-001",
                seq=2,
                round_num=0,
                kind=StepKind.REVIEW,
                status=StepStatus.PASSED,
                summary="review",
                started_at="2026-12-10T00:02:00Z",
            )
        )
        store.add_findings(
            [
                ReviewFinding(
                    id="f-1",
                    run_id="run-001",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="security",
                    file_path="app/core.py",
                    title="Security recurrence",
                )
            ]
        )

    # 2. `lesson stats` table + JSON with zero subprocesses
    with monkeypatch.context() as mp:
        mp.setattr(
            subprocess,
            "run",
            lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("lesson stats must never invoke git subprocesses")
            ),
        )
        stats_json_res = cli_runner.invoke(app, ["lesson", "stats", *p_args, "--json"])
        stats_tbl_res = cli_runner.invoke(app, ["lesson", "stats", *p_args])
    assert stats_json_res.exit_code == 0, stats_json_res.stdout
    assert stats_tbl_res.exit_code == 0, stats_tbl_res.stdout
    stats_by_id = {item["lesson_id"]: item for item in json.loads(stats_json_res.stdout)}
    assert stats_by_id["LES-001"]["inject_runs_count"] == 1
    assert stats_by_id["LES-001"]["recurrence_runs_count"] == 1
    assert stats_by_id["LES-001"]["reviewed_without_recurrence_count"] == 0
    assert stats_by_id["LES-001"]["recurrence_rate"] == 1.0
    assert "ineffective" in stats_by_id["LES-001"]["flags"]
    assert stats_by_id["LES-001"]["matched_files_count"] is None
    assert "LES-001" in stats_tbl_res.stdout
    assert "100%" in stats_tbl_res.stdout

    # Separate unknown-path negative check: missing file_path on an anchored lesson neither
    # attributes recurrence nor fabricates clean reviewed graduation.
    from forgecruise.models import StepOutcomeCode

    with RuntimeStore(runtime_db) as store:
        store.create_run(
            RunRecord(
                id="run-unk-path",
                spec_id=spec.id,
                phase=RunPhase.MERGED,
                branch_name="fc/FIX-001-unk",
                target_branch="main",
                changed_files=["app/core.py"],
                lessons_used=["LES-001"],
                started_at="2026-12-11T00:00:00Z",
            )
        )
        store.add_step(
            TimelineStep(
                id="st-unk-1",
                run_id="run-unk-path",
                seq=1,
                round_num=0,
                kind=StepKind.CODING,
                status=StepStatus.PASSED,
                summary="coding",
                lessons_injected=["LES-001"],
                started_at="2026-12-11T00:01:00Z",
            )
        )
        store.add_step(
            TimelineStep(
                id="st-unk-2",
                run_id="run-unk-path",
                seq=2,
                round_num=0,
                kind=StepKind.REVIEW,
                status=StepStatus.FAILED,
                outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
                summary="blocked",
                started_at="2026-12-11T00:02:00Z",
            )
        )
        store.add_findings(
            [
                ReviewFinding(
                    id="f-unk-path",
                    run_id="run-unk-path",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="security",
                    file_path=None,
                    title="Missing path finding",
                )
            ]
        )
    unk_stats = {
        item["lesson_id"]: item
        for item in json.loads(
            cli_runner.invoke(app, ["lesson", "stats", *p_args, "--json"]).stdout
        )
    }
    # run-unk-path counts as an exposure (inject_runs_count == 2) without inflating
    # reviewed_inject_runs_count (still 1) or recurrence_runs_count (still 1).
    assert unk_stats["LES-001"]["inject_runs_count"] == 2
    assert unk_stats["LES-001"]["reviewed_inject_runs_count"] == 1
    assert unk_stats["LES-001"]["recurrence_runs_count"] == 1

    # 3. `lesson audit` runs Git glob/churn checks, overlapping globs, and budget simulation
    audit_json_res = cli_runner.invoke(app, ["lesson", "audit", *p_args, "--json"])
    audit_tbl_res = cli_runner.invoke(app, ["lesson", "audit", *p_args])
    assert audit_json_res.exit_code == 0, audit_json_res.stdout
    assert audit_tbl_res.exit_code == 0, audit_tbl_res.stdout
    audit_data = json.loads(audit_json_res.stdout)
    assert audit_data["evidence_scope"] == "project"
    audit_by_id = {item["lesson_id"]: item for item in audit_data["lessons"]}
    assert audit_by_id["LES-001"]["matched_files_count"] >= 1
    assert audit_by_id["LES-001"]["churn_commits"] >= 1
    assert "glob_partial_miss" in audit_by_id["LES-002"]["flags"]
    assert audit_by_id["LES-002"]["unmatched_globs"] == ["nonexistent/dir/**"]
    assert any(
        pair["lesson_a"] == "LES-001" and pair["lesson_b"] == "LES-002"
        for pair in audit_data["overlapping_globs"]
    )
    fix_budget = audit_data["budget_simulation"]["by_kind"]["fix"]
    assert fix_budget["selected_ids"] == ["LES-001"]
    assert fix_budget["dropped_ids"] == ["LES-002"]
    assert fix_budget["within_budget"] is False
    assert "Prompt Budget Simulation" in audit_tbl_res.stdout

    # 4. `lesson deprecate` + `lesson list` shows Priority and deprecated status
    dep_res = cli_runner.invoke(app, ["lesson", "deprecate", "LES-002", *p_args, "--json"])
    assert dep_res.exit_code == 0, dep_res.stdout
    dep_data = json.loads(dep_res.stdout)
    assert dep_data["status"] == "deprecated"
    assert dep_data["deprecated_at"] is not None
    # Invalid transition: cannot deprecate candidate lesson
    bad_dep = cli_runner.invoke(app, ["lesson", "deprecate", "LES-003", *p_args, "--json"])
    assert bad_dep.exit_code == 1

    list_tbl = cli_runner.invoke(app, ["lesson", "list", *p_args])
    assert list_tbl.exit_code == 0, list_tbl.stdout
    assert "Priority" in list_tbl.stdout
    assert "deprecated" in list_tbl.stdout
    assert "core" in list_tbl.stdout

    # 5. `lesson validate` on active & deprecated, rejected on candidate
    val_res = cli_runner.invoke(app, ["lesson", "validate", "LES-001", *p_args, "--json"])
    assert val_res.exit_code == 0, val_res.stdout
    assert json.loads(val_res.stdout)["last_validated_at"] is not None
    bad_val = cli_runner.invoke(app, ["lesson", "validate", "LES-003", *p_args, "--json"])
    assert bad_val.exit_code == 1

    # 6. `lesson supersede` multi-source atomic replace (LES-001 + LES-002 -> LES-003)
    sup_res = cli_runner.invoke(
        app,
        ["lesson", "supersede", "LES-001", "LES-002", "--by", "LES-003", *p_args, "--json"],
    )
    assert sup_res.exit_code == 0, sup_res.stdout
    sup_data = json.loads(sup_res.stdout)
    assert sup_data["new_lesson"]["id"] == "LES-003"
    assert sup_data["new_lesson"]["status"] == "active"
    assert {item["id"] for item in sup_data["superseded_lessons"]} == {"LES-001", "LES-002"}
    assert all(
        item["status"] == "archived" and item["superseded_by"] == "LES-003"
        for item in sup_data["superseded_lessons"]
    )
    # Journal file never left inside Git-tracked specs/lessons/
    assert not (temp_repo / "specs" / "lessons" / ".supersede-tx.json").exists()

    # Invalid supersede: cannot supersede already-archived lesson
    bad_sup = cli_runner.invoke(
        app,
        ["lesson", "supersede", "LES-001", "--by", "LES-003", *p_args, "--json"],
    )
    assert bad_sup.exit_code == 1

    # 7. Single-source supersede with `--no-activate-new` on an already-active successor
    lesson_store.save_lesson(
        Lesson(
            id="LES-004",
            title="Active rule to replace",
            status=LessonStatus.ACTIVE,
            cue="Cue",
            guidance="Guidance",
        )
    )
    single_sup = cli_runner.invoke(
        app,
        [
            "lesson",
            "supersede",
            "LES-004",
            "--by",
            "LES-003",
            "--no-activate-new",
            *p_args,
            "--json",
        ],
    )
    assert single_sup.exit_code == 0, single_sup.stdout
    single_sup_data = json.loads(single_sup.stdout)
    assert single_sup_data["new_lesson"]["status"] == "active"
    assert single_sup_data["superseded_lessons"][0]["superseded_by"] == "LES-003"

    # 8. `lesson promote` archives lesson with promotion_target; rejects archived or empty --to
    prom_res = cli_runner.invoke(
        app,
        ["lesson", "promote", "LES-003", "--to", "ruff:S603", *p_args, "--json"],
    )
    assert prom_res.exit_code == 0, prom_res.stdout
    prom_data = json.loads(prom_res.stdout)
    assert prom_data["status"] == "archived"
    assert prom_data["promotion_target"] == "ruff:S603"

    bad_prom = cli_runner.invoke(
        app,
        ["lesson", "promote", "LES-003", "--to", "ruff:S603", *p_args, "--json"],
    )
    assert bad_prom.exit_code == 1

    # Verify every mutation emitted `lesson.updated` events in RuntimeStore
    with RuntimeStore(runtime_db, read_only=True) as ro_store:
        lesson_events = [
            ev.message for ev in ro_store.list_events() if ev.event_type == "lesson.updated"
        ]
    assert any("Deprecated lesson LES-002" in msg for msg in lesson_events)
    assert any("Validated lesson LES-001" in msg for msg in lesson_events)
    assert any("Superseded LES-001, LES-002 by LES-003" in msg for msg in lesson_events)
    assert any("Promoted lesson LES-003 to ruff:S603" in msg for msg in lesson_events)


def test_cli_lesson_distill_local_commit_stat_and_fallback(tmp_path: Path) -> None:
    """Verify `lesson distill` uses local commit `--stat` only and falls back cleanly."""
    import subprocess

    from forgecruise.models import (
        FindingDisposition,
        FindingSeverity,
        ReviewFinding,
        RunPhase,
        RunRecord,
        SpecContract,
        SpecKind,
        SpecStatus,
    )
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.store import RuntimeStore

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Test Bot"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    (repo / "src" / "app.py").write_text("x = 2\ny = 3\n", encoding="utf-8")
    sensitive_suffix = "Z" * 110
    (repo / "src" / f"ghp_{sensitive_suffix}.txt").write_text("test\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "fix"], cwd=repo, check=True, capture_output=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    # Add an uncommitted dirty file in the working tree that MUST NEVER appear in distilled stat!
    (repo / "src" / "dirty_uncommitted.py").write_text("SECRET_DIRTY = 1\n", encoding="utf-8")

    init_res = cli_runner.invoke(app, ["init", "--path", str(repo), "--json"])
    assert init_res.exit_code == 0, init_res.stdout

    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.save_spec(
        SpecContract(
            id="FIX-010",
            slug="app-fix",
            title="Fix app bug",
            kind=SpecKind.FIX,
            status=SpecStatus.READY,
            target_branch="main",
            allowed_paths=["src/app.py"],
            body_markdown="## Goal\nFix app.\n",
        )
    )

    runtime_db = repo / ".forgecruise" / "state" / "runtime.db"
    with RuntimeStore(runtime_db) as store:
        store.create_run(
            RunRecord(
                id="run-commit-stat",
                spec_id="FIX-010",
                phase=RunPhase.MERGED,
                branch_name="fc/fix-010",
                target_branch="main",
                base_sha=base_sha,
                head_sha=head_sha,
                autofix_round=1,
                changed_files=["src/app.py"],
            )
        )
        store.add_findings(
            [
                ReviewFinding(
                    id="f-active",
                    run_id="run-commit-stat",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="correctness",
                    title="Guard zero division",
                    detail="Check divisor before dividing.",
                    disposition=FindingDisposition.ACTIVE,
                )
            ]
        )
        # Second run with missing/unavailable commit SHA -> must fall back cleanly
        store.create_run(
            RunRecord(
                id="run-missing-sha",
                spec_id="FIX-010",
                phase=RunPhase.MERGED,
                branch_name="fc/fix-010-2",
                target_branch="main",
                base_sha="a" * 40,
                head_sha="b" * 40,
                autofix_round=1,
                changed_files=["src/app.py"],
            )
        )
        store.add_findings(
            [
                ReviewFinding(
                    id="f-active-2",
                    run_id="run-missing-sha",
                    round_num=0,
                    severity=FindingSeverity.MAJOR,
                    category="correctness",
                    title="Validate input range",
                    detail="Reject negative inputs.",
                    disposition=FindingDisposition.ACTIVE,
                )
            ]
        )

    res_stat = cli_runner.invoke(
        app,
        ["lesson", "distill", "--run", "run-commit-stat", "--path", str(repo), "--json"],
    )
    assert res_stat.exit_code == 0, res_stat.stdout
    les_stat = json.loads(res_stat.stdout)
    assert "Aggregate committed change context (unverified):" in les_stat["guidance"]
    assert "src/app.py" in les_stat["guidance"]
    assert "[REDACTED]" in les_stat["guidance"]
    assert sensitive_suffix[-30:] not in les_stat["guidance"]
    assert "dirty_uncommitted.py" not in les_stat["guidance"]
    assert "Verified fix" not in les_stat["guidance"]

    res_fallback = cli_runner.invoke(
        app,
        ["lesson", "distill", "--run", "run-missing-sha", "--path", str(repo), "--json"],
    )
    assert res_fallback.exit_code == 0, res_fallback.stdout
    les_fallback = json.loads(res_fallback.stdout)
    assert "Validate input range" in les_fallback["title"]
    assert "Aggregate committed change context" not in les_fallback["guidance"]

    # A valid local commit pair must still be skipped before any promisor object reads.
    from forgecruise.cli.main import _extract_local_commit_change_context
    from forgecruise.models import RunDetail

    subprocess.run(["git", "config", "remote.origin.promisor", "true"], cwd=repo, check=True)
    with RuntimeStore(runtime_db) as store:
        run = store.get_run("run-commit-stat")
        assert run is not None
        detail = RunDetail.model_validate(run.model_dump())
    assert _extract_local_commit_change_context(repo, detail) == (None, False)


def test_run_git_stdout_bounded_waits_after_stdout_eof_and_enforces_limits() -> None:
    """Verify `_run_git_stdout_bounded` waits for healthy exit after EOF and bounds size/time."""
    import os

    from forgecruise.cli.main import _run_git_stdout_bounded

    env = dict(os.environ)

    # 1. Child closes stdout before process exit completes -> must wait and return stdout cleanly
    eof_then_exit = [
        sys.executable,
        "-c",
        "import os, time; os.write(1, b'stat-ok\\n'); os.close(1); time.sleep(0.05)",
    ]
    assert (
        _run_git_stdout_bounded(eof_then_exit, env=env, timeout_sec=2.0, max_bytes=1024)
        == b"stat-ok\n"
    )

    # 2. Oversized stdout -> discarded gracefully (returns None)
    oversize_cmd = [sys.executable, "-c", "import sys; sys.stdout.write('X' * 500)"]
    assert _run_git_stdout_bounded(oversize_cmd, env=env, timeout_sec=2.0, max_bytes=100) is None

    # 3. Child closes stdout then hangs past timeout -> killed and returns None
    hang_after_eof = [
        sys.executable,
        "-c",
        "import os, time; os.write(1, b'late\\n'); os.close(1); time.sleep(5.0)",
    ]
    assert (
        _run_git_stdout_bounded(hang_after_eof, env=env, timeout_sec=0.15, max_bytes=1024) is None
    )


def test_cli_spec_retarget_acquires_orchestrator_lock_before_specs_lock_and_store(
    temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`spec retarget` must contend cleanly on `orchestrator.lock` before `_spec_lock`/DB."""
    import importlib

    cli_spec = importlib.import_module("forgecruise.cli.spec")
    from forgecruise.config import state_dir_path
    from forgecruise.scheduler import ProcessFileLock

    cli_runner = CliRunner()
    p_args = ["--path", str(temp_repo)]
    create_res = cli_runner.invoke(
        app,
        [
            "spec",
            "new",
            "fix",
            "retarget-lock-check",
            "--title",
            "Retarget lock check",
            *p_args,
            "--json",
        ],
    )
    assert create_res.exit_code == 0, create_res.stdout
    spec_id = json.loads(create_res.stdout)["id"]

    # Track lock acquisition order and verify RuntimeStore is not opened while contended
    acquired_order: list[str] = []
    orig_resource_lock = cli_spec._resource_lock
    orig_runtime_store = cli_spec.RuntimeStore
    store_opened = False

    def spy_resource_lock(lock_path: Path, **kwargs: Any) -> Any:
        acquired_order.append(lock_path.name)
        return orig_resource_lock(lock_path, **kwargs)

    def spy_runtime_store(*args: Any, **kwargs: Any) -> Any:
        nonlocal store_opened
        store_opened = True
        return orig_runtime_store(*args, **kwargs)

    monkeypatch.setattr(cli_spec, "_resource_lock", spy_resource_lock)
    monkeypatch.setattr(cli_spec, "RuntimeStore", spy_runtime_store)

    orch_lock_path = state_dir_path(temp_repo) / "orchestrator.lock"
    with ProcessFileLock(orch_lock_path, mode="daemon"):
        res = cli_runner.invoke(
            app,
            [
                "spec",
                "retarget",
                spec_id,
                "--target-branch",
                "feat/locked",
                "--base-branch",
                "main",
                *p_args,
                "--json",
            ],
        )
    assert res.exit_code == 1
    assert "already running" in json.loads(res.stdout)["error"]
    assert acquired_order == ["orchestrator.lock"]
    assert store_opened is False

    # After release, retarget acquires orchestrator.lock BEFORE specs.lock and succeeds
    acquired_order.clear()
    ok_res = cli_runner.invoke(
        app,
        [
            "spec",
            "retarget",
            spec_id,
            "--target-branch",
            "feat/locked",
            "--base-branch",
            "main",
            *p_args,
            "--json",
        ],
    )
    assert ok_res.exit_code == 0, ok_res.stdout
    assert acquired_order == ["orchestrator.lock", "specs.lock"]
    assert store_opened is True


def test_cli_run_hold_unhold_and_audited_approve_boundary(temp_repo: Path) -> None:
    """CLI run hold/unhold and audited approve-boundary enforce ControlPolicyConfig & request_id."""
    from forgecruise.config import (
        ApprovalPolicyConfig,
        ControlPolicyConfig,
        load_config,
        resolve_workspace,
        save_config,
    )
    from forgecruise.models import (
        ControlIntentStatus,
        NeedsHumanGate,
        RunPhase,
        compute_boundary_pause_digest,
    )
    from forgecruise.runners.mock import MockRunner, MockScenario
    from forgecruise.scheduler import ProcessFileLock
    from forgecruise.store import RuntimeStore

    cfg = load_config(temp_repo).model_copy(
        update={
            "default_verify_cmd": "true",
            "protected_branches": ["main"],
            "approval_policy": ApprovalPolicyConfig(
                authorized_approvers=["pr-only"],
                bot_accounts=["fc-bot"],
            ),
            "control_policy": ControlPolicyConfig(
                boundary_approvers=["boundary-lead"],
                hold_operators=["ops-lead"],
                require_actor=True,
            ),
        }
    )
    save_config(temp_repo, cfg)
    cli_runner = CliRunner()
    p_args = ["--path", str(temp_repo)]

    # Create a ready FIX spec.
    res_new = cli_runner.invoke(
        app,
        ["spec", "new", "fix", "cli-hold-test", "--allowed-path", "app/", *p_args, "--json"],
    )
    assert res_new.exit_code == 0, res_new.stdout
    spec_id = json.loads(res_new.stdout)["id"]
    assert cli_runner.invoke(app, ["spec", "ready", spec_id, *p_args]).exit_code == 0

    # 1. Unauthorized actor / bot / missing actor are rejected on run hold.
    bad_hold = cli_runner.invoke(
        app, ["run", "hold", spec_id, "--reason", "freeze", "--actor", "pr-only", *p_args, "--json"]
    )
    assert bad_hold.exit_code == 1
    assert "not authorized" in json.loads(bad_hold.stdout)["error"]

    bot_hold = cli_runner.invoke(
        app, ["run", "hold", spec_id, "--reason", "freeze", "--actor", "fc-bot", *p_args, "--json"]
    )
    assert bot_hold.exit_code == 1
    assert "bot_accounts" in json.loads(bot_hold.stdout)["error"]

    # 2. Authorized hold succeeds directly (unlocked) and replays idempotently with --request-id.
    ok_hold = cli_runner.invoke(
        app,
        [
            "run",
            "hold",
            spec_id,
            "--reason",
            "release freeze",
            "--actor",
            "ops-lead",
            "--request-id",
            "req-cli-hold-1",
            *p_args,
            "--json",
        ],
    )
    assert ok_hold.exit_code == 0, ok_hold.stdout
    hold_data = json.loads(ok_hold.stdout)
    assert hold_data["ok"] is True
    assert hold_data["held"] is True
    assert hold_data["hold_reason"] == "release freeze"
    assert hold_data["held_by"] == "ops-lead"
    assert hold_data["request_id"] == "req-cli-hold-1"

    # Unhold clears hold.
    ok_unhold = cli_runner.invoke(
        app,
        [
            "run",
            "unhold",
            spec_id,
            "--actor",
            "ops-lead",
            "--request-id",
            "req-cli-unhold-1",
            *p_args,
            "--json",
        ],
    )
    assert ok_unhold.exit_code == 0, ok_unhold.stdout
    assert json.loads(ok_unhold.stdout)["held"] is False

    # Replaying req-cli-hold-1 does NOT re-hold the spec!
    replay_hold = cli_runner.invoke(
        app,
        [
            "run",
            "hold",
            spec_id,
            "--reason",
            "release freeze",
            "--actor",
            "ops-lead",
            "--request-id",
            "req-cli-hold-1",
            *p_args,
            "--json",
        ],
    )
    assert replay_hold.exit_code == 0, replay_hold.stdout
    assert json.loads(replay_hold.stdout)["held"] is False
    assert json.loads(replay_hold.stdout)["intent_id"] == hold_data["intent_id"]

    # 3. Daemon-locked hold enqueues a PENDING ControlIntent.
    lock_path = temp_repo / ".forgecruise" / "state" / "orchestrator.lock"
    with ProcessFileLock(lock_path, mode="daemon", scope="project:test"):
        queued_hold = cli_runner.invoke(
            app,
            [
                "run",
                "hold",
                spec_id,
                "--reason",
                "daemon freeze",
                "--actor",
                "ops-lead",
                "--request-id",
                "req-daemon-hold-1",
                *p_args,
                "--json",
            ],
        )
        assert queued_hold.exit_code == 0, queued_hold.stdout
        qh_data = json.loads(queued_hold.stdout)
        assert qh_data["accepted"] is True
        assert qh_data["status"] == ControlIntentStatus.PENDING.value
        assert qh_data["actor"] == "ops-lead"
        assert qh_data["request_id"] == "req-daemon-hold-1"

        # Replay while daemon locked returns exact same intent_id.
        queued_replay = cli_runner.invoke(
            app,
            [
                "run",
                "hold",
                spec_id,
                "--reason",
                "daemon freeze",
                "--actor",
                "ops-lead",
                "--request-id",
                "req-daemon-hold-1",
                *p_args,
                "--json",
            ],
        )
        assert queued_replay.exit_code == 0, queued_replay.stdout
        assert json.loads(queued_replay.stdout)["intent_id"] == qh_data["intent_id"]

    # 4. Pre-PR Gate #2 pause -> audited approve-boundary with digest, actor, and request_id.
    res_g2 = cli_runner.invoke(
        app,
        ["spec", "new", "fix", "cli-g2-digest", "--allowed-path", "app/", *p_args, "--json"],
    )
    assert res_g2.exit_code == 0, res_g2.stdout
    g2_id = json.loads(res_g2.stdout)["id"]
    assert cli_runner.invoke(app, ["spec", "ready", g2_id, *p_args]).exit_code == 0

    from forgecruise.factory import build_engine
    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.specs import FilesystemSpecStore

    ctx = resolve_workspace(temp_repo)
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    lesson_store = FilesystemLessonStore(temp_repo / "specs" / "lessons")
    with RuntimeStore(ctx.runtime_db) as store:
        engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
        engine.runner = MockRunner(
            scenarios={g2_id: MockScenario(initial_files={"other/outside.py": "x = 1\n"})}
        )
        engine.runtime.runner = engine.runner
        paused_runs = engine.tick(spec_id=g2_id)
        assert len(paused_runs) == 1
        paused = paused_runs[0]
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused.pr_number is None  # pre-PR pause!
        assert paused.head_sha is not None
        live_digest = compute_boundary_pause_digest(paused)
        assert live_digest is not None

    # Wrong pause digest is rejected.
    wrong_digest = cli_runner.invoke(
        app,
        [
            "run",
            "approve-boundary",
            g2_id,
            "--sha",
            paused.head_sha,
            "--expected-pause-digest",
            f"sha256:{'0' * 64}",
            "--actor",
            "boundary-lead",
            *p_args,
            "--json",
        ],
    )
    assert wrong_digest.exit_code == 1
    assert "Pause digest mismatch" in json.loads(wrong_digest.stdout)["error"]

    # Unauthorized actor is rejected.
    wrong_actor = cli_runner.invoke(
        app,
        [
            "run",
            "approve-boundary",
            g2_id,
            "--sha",
            paused.head_sha,
            "--expected-pause-digest",
            live_digest,
            "--actor",
            "ops-lead",
            *p_args,
            "--json",
        ],
    )
    assert wrong_actor.exit_code == 1
    assert "not authorized" in json.loads(wrong_actor.stdout)["error"]

    # Valid audited approve-boundary succeeds and records actor/request_id on boundary_approved.
    ok_ab = cli_runner.invoke(
        app,
        [
            "run",
            "approve-boundary",
            g2_id,
            "--sha",
            paused.head_sha,
            "--expected-pause-digest",
            live_digest,
            "--actor",
            "boundary-lead",
            "--request-id",
            "req-ab-1",
            *p_args,
            "--json",
        ],
    )
    assert ok_ab.exit_code == 0, ok_ab.stdout
    ab_data = json.loads(ok_ab.stdout)
    assert ab_data["ok"] is True
    assert ab_data["actor"] == "boundary-lead"
    assert ab_data["request_id"] == "req-ab-1"
    assert ab_data["pause_digest"] == live_digest

    # Resume and confirm run.boundary_approved carries actor and request_id!
    with RuntimeStore(ctx.runtime_db) as store:
        engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
        resumed_runs = engine.tick(spec_id=g2_id)
        assert len(resumed_runs) == 1
        assert resumed_runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        ab_events = store.list_events_by_types(["run.boundary_approved"], run_ids=[paused.id])
        assert len(ab_events) == 1
        assert ab_events[0].payload.get("actor") == "boundary-lead"
        assert ab_events[0].payload.get("request_id") == "req-ab-1"

    # Gateway retry with same --request-id AFTER pause was already consumed replays idempotently!
    replay_ab = cli_runner.invoke(
        app,
        [
            "run",
            "approve-boundary",
            g2_id,
            "--sha",
            paused.head_sha,
            "--expected-pause-digest",
            live_digest,
            "--actor",
            "boundary-lead",
            "--request-id",
            "req-ab-1",
            *p_args,
            "--json",
        ],
    )
    assert replay_ab.exit_code == 0, replay_ab.stdout
    replay_data = json.loads(replay_ab.stdout)
    assert replay_data["intent_id"] == ab_data["intent_id"]
    assert replay_data["status"] == ControlIntentStatus.APPLIED.value
    assert replay_data["completed"] is True


def test_cli_run_set_verify_profile_direct_daemon_and_db_free_verify(
    temp_repo: Path,
) -> None:
    """CLI `run set-verify-profile` enforces policy/rank/idempotency and keeps `verify` DB-free."""
    from forgecruise.config import (
        ApprovalPolicyConfig,
        ControlPolicyConfig,
        ProjectConfig,
        VerifyProfileRule,
        runtime_db_path,
        save_config,
        specs_root_path,
        state_dir_path,
    )
    from forgecruise.models import ControlIntentKind, ControlIntentStatus, SpecKind
    from forgecruise.scheduler import ProcessFileLock
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.workspace import GitWorktreeSandbox

    cli_runner = CliRunner()
    cfg = ProjectConfig(
        project_name="cli-esc",
        default_branch="main",
        default_verify_cmd="true",
        approval_policy=ApprovalPolicyConfig(bot_accounts=["fc-bot"]),
        control_policy=ControlPolicyConfig(profile_escalators=["sec-lead"]),
        verify_profiles=[
            VerifyProfileRule(name="dev", branches=["dev/*"], rank=10, default_verify_cmd="true"),
            VerifyProfileRule(
                name="strict", branches=["release/*"], rank=50, default_verify_cmd="true"
            ),
            VerifyProfileRule(
                name="strict-peer", branches=["audit/*"], rank=50, default_verify_cmd="true"
            ),
        ],
    )
    save_config(temp_repo, cfg)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="cli-esc",
        title="CLI profile escalation",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    p_args = ["--path", str(temp_repo)]

    # 1. Unauthorized actor rejected.
    unauth = cli_runner.invoke(
        app,
        ["run", "set-verify-profile", spec.id, "--profile", "dev", "--actor", "nope", *p_args],
    )
    assert unauth.exit_code == 1

    # 2. Authorized escalation to dev (rank 10) succeeds and persists in spec_controls.
    res_dev = cli_runner.invoke(
        app,
        [
            "run",
            "set-verify-profile",
            spec.id,
            "--profile",
            "dev",
            "--actor",
            "sec-lead",
            "--request-id",
            "req-cli-dev",
            *p_args,
            "--json",
        ],
    )
    assert res_dev.exit_code == 0, res_dev.stdout
    dev_data = json.loads(res_dev.stdout)
    assert dev_data["ok"] is True
    assert dev_data["profile"] == "dev"
    assert dev_data["forced_verify_profile"] == "dev"
    assert dev_data["changed"] is True

    # Replaying the same --request-id with a DIFFERENT --profile must report the actual
    # replayed intent profile ("dev"), never falsely confirming "strict"!
    replay_direct = cli_runner.invoke(
        app,
        [
            "run",
            "set-verify-profile",
            spec.id,
            "--profile",
            "strict",
            "--actor",
            "sec-lead",
            "--request-id",
            "req-cli-dev",
            *p_args,
            "--json",
        ],
    )
    assert replay_direct.exit_code == 0, replay_direct.stdout
    replay_direct_data = json.loads(replay_direct.stdout)
    assert replay_direct_data["profile"] == "dev"
    assert replay_direct_data["forced_verify_profile"] == "dev"
    assert replay_direct_data["changed"] is False

    # 3. Same-name idempotent no-op succeeds with changed=False.
    res_noop = cli_runner.invoke(
        app,
        [
            "run",
            "set-verify-profile",
            spec.id,
            "--profile",
            "dev",
            "--actor",
            "sec-lead",
            *p_args,
            "--json",
        ],
    )
    assert res_noop.exit_code == 0, res_noop.stdout
    assert json.loads(res_noop.stdout)["changed"] is False

    # 4. Escalate to strict (rank 50), then reject equal-rank different-name & downgrade.
    res_strict = cli_runner.invoke(
        app,
        [
            "run",
            "set-verify-profile",
            spec.id,
            "--profile",
            "strict",
            "--actor",
            "sec-lead",
            *p_args,
            "--json",
        ],
    )
    assert res_strict.exit_code == 0, res_strict.stdout
    assert json.loads(res_strict.stdout)["forced_verify_profile"] == "strict"

    res_eq = cli_runner.invoke(
        app,
        [
            "run",
            "set-verify-profile",
            spec.id,
            "--profile",
            "strict-peer",
            "--actor",
            "sec-lead",
            *p_args,
            "--json",
        ],
    )
    assert res_eq.exit_code == 1

    res_down = cli_runner.invoke(
        app,
        [
            "run",
            "set-verify-profile",
            spec.id,
            "--profile",
            "dev",
            "--actor",
            "sec-lead",
            *p_args,
            "--json",
        ],
    )
    assert res_down.exit_code == 1

    # 5. Daemon-locked enqueue mode enqueues SET_VERIFY_PROFILE intent cleanly.
    spec2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="cli-esc-daemon",
        title="CLI daemon enqueue",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec2.id)
    lock_path = state_dir_path(temp_repo) / "orchestrator.lock"
    with ProcessFileLock(lock_path, mode="daemon", scope="project:cli-esc"):
        enq = cli_runner.invoke(
            app,
            [
                "run",
                "set-verify-profile",
                spec2.id,
                "--profile",
                "strict",
                "--actor",
                "sec-lead",
                "--request-id",
                "req-cli-daemon-1",
                *p_args,
                "--json",
            ],
        )
        assert enq.exit_code == 0, enq.stdout
        enq_data = json.loads(enq.stdout)
        assert enq_data["accepted"] is True
        assert enq_data["kind"] == ControlIntentKind.SET_VERIFY_PROFILE.value
        assert enq_data["profile"] == "strict"
        assert enq_data["status"] == ControlIntentStatus.PENDING.value

        # Replaying daemon --request-id with a different --profile reports actual queued profile!
        replay_enq = cli_runner.invoke(
            app,
            [
                "run",
                "set-verify-profile",
                spec2.id,
                "--profile",
                "dev",
                "--actor",
                "sec-lead",
                "--request-id",
                "req-cli-daemon-1",
                *p_args,
                "--json",
            ],
        )
        assert replay_enq.exit_code == 0, replay_enq.stdout
        replay_enq_data = json.loads(replay_enq.stdout)
        assert replay_enq_data["intent_id"] == enq_data["intent_id"]
        assert replay_enq_data["profile"] == "strict"

    # 6. Standalone `forgecruise verify` stays strictly DB-free (never creates runtime.db).
    db_path = runtime_db_path(temp_repo)
    if db_path.exists():
        db_path.unlink()
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, _base = sandbox.prepare_worktree(spec.id, f"fc/{spec.id}-dbfree", "main")
    try:
        v_res = cli_runner.invoke(
            app,
            ["verify", spec.id, "--worktree", str(wt), *p_args, "--json"],
        )
        assert v_res.exit_code == 0, v_res.stdout
        assert not db_path.exists()
    finally:
        sandbox.cleanup_worktree(wt)


def test_solo_do_optional_timeout_flag_defaults_and_heartbeat_formatting(
    tmp_path: Path,
    git_repo_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FEAT-074: `do` omits default 3600s budget, formats heartbeat, and keeps `--timeout`."""
    import re
    import threading
    import time

    from forgecruise.cli import solo as solo_cli
    from forgecruise.models import (
        CodingRequest,
        CodingResult,
        Lesson,
        ReviewCompletionStatus,
        ReviewRequest,
        ReviewResult,
    )
    from forgecruise.solo import SoloTaskRunner
    from forgecruise.solo_store import ENV_SOLO_STATE_DIR, SoloStore

    monkeypatch.setenv(ENV_SOLO_STATE_DIR, str(tmp_path / "solo-state"))
    repo = git_repo_factory(tmp_path / "solo-timeout-cli-repo")
    cli_runner = CliRunner()

    # 1. `do --help` documents optional `--timeout` and adds no new timeout flags
    help_res = cli_runner.invoke(app, ["do", "--help"], env={"COLUMNS": "140"})
    assert help_res.exit_code == 0, help_res.stdout
    help_plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", help_res.stdout)
    assert "--timeout" in help_plain
    assert "default 3600" not in help_plain.lower()
    assert "--idle-timeout" not in help_plain
    assert "--verify-timeout" not in help_plain

    class _SlowSoloFakeRunner:
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: threading.Event | None = None,
        ) -> CodingResult:
            time.sleep(0.12)
            (request.worktree_path / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"hello {name.strip()}"\n',
                encoding="utf-8",
            )
            return CodingResult(summary="ok", duration_ms=10)

        def run_review(
            self,
            request: ReviewRequest,
            *,
            stop_event: threading.Event | None = None,
        ) -> ReviewResult:
            return ReviewResult(
                summary="clean",
                findings=[],
                completion_status=ReviewCompletionStatus.COMPLETE,
                duration_ms=5,
            )

    fake_runner = _SlowSoloFakeRunner()
    real_ctor = SoloTaskRunner
    monkeypatch.setattr(solo_cli, "DEFAULT_HEARTBEAT_TICK_SEC", 0.03)
    monkeypatch.setattr(
        solo_cli,
        "SoloTaskRunner",
        lambda st, **kw: real_ctor(st, coding_runner=fake_runner, review_runner=fake_runner, **kw),
    )

    # 2. Without `--timeout`: unbounded total budget (`None`) & elapsed-only heartbeat
    unbounded = cli_runner.invoke(
        app,
        [
            "do",
            "Run without total budget",
            "--agent",
            "codex",
            "--reviewer",
            "codex",
            "--no-verify",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert unbounded.exit_code == 0, f"stdout={unbounded.stdout}\nstderr={unbounded.stderr}"
    unbounded_data = json.loads(unbounded.stdout)
    assert unbounded_data["ok"] is True
    assert unbounded_data["budgets"] == {
        "coding_timeout_sec": 14400.0,
        "review_timeout_sec": 7200.0,
        "verify_timeout_sec": 7200.0,
        "agent_idle_timeout_sec": 1200,
        "verify_idle_timeout_sec": 1800,
        "total_timeout_sec": None,
    }
    unbounded_hb = [line for line in unbounded.stderr.splitlines() if line.startswith("[solo]")]
    assert unbounded_hb
    assert all("elapsed=" in line for line in unbounded_hb)
    assert all("rem " not in line and "/3600s" not in line for line in unbounded_hb)

    # 3. With explicit `--timeout 90`: records total budget & renders countdown
    bounded = cli_runner.invoke(
        app,
        [
            "do",
            "Run with explicit total budget",
            "--agent",
            "codex",
            "--reviewer",
            "codex",
            "--no-verify",
            "--timeout",
            "90",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert bounded.exit_code == 0, f"stdout={bounded.stdout}\nstderr={bounded.stderr}"
    bounded_data = json.loads(bounded.stdout)
    assert bounded_data["ok"] is True
    assert bounded_data["budgets"]["total_timeout_sec"] == 90.0
    assert bounded_data["budgets"]["coding_timeout_sec"] == 14400.0
    assert bounded_data["budgets"]["agent_idle_timeout_sec"] == 1200
    assert bounded_data["budgets"]["verify_idle_timeout_sec"] == 1800
    bounded_hb = [line for line in bounded.stderr.splitlines() if line.startswith("[solo]")]
    assert bounded_hb
    assert any("/90s (rem " in line for line in bounded_hb)
    assert SoloStore(repo).get_task(bounded_data["task_id"]) is not None


@pytest.mark.parametrize("command", ["cancel", "decide"])
def test_research_request_rejects_busy_non_daemon_before_db_access(
    temp_repo: Path, command: str
) -> None:
    from forgecruise.scheduler import ProcessFileLock

    state = temp_repo / ".forgecruise" / "state"
    args = [
        "research",
        command,
        "SPIKE-001",
        "--path",
        str(temp_repo),
        "--json",
        "--request-id",
        "busy-request",
    ]
    if command == "decide":
        args += ["--action", "defer", "--revision", "0", "--decision-sha", "a" * 64]
    with ProcessFileLock(state / "orchestrator.lock", mode="control"):
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 1
        assert "non-daemon" in json.loads(result.stdout)["error"]
        assert not (state / "runtime.db").exists()


def test_direct_research_cancel_interruption_never_retargets_replacement(
    temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forgecruise.models import ControlIntentKind, ControlIntentStatus
    from forgecruise.research.models import ResearchBudget
    from forgecruise.store import RuntimeStore

    db = temp_repo / ".forgecruise" / "state" / "runtime.db"
    spec_id = "SPIKE-001"
    args = [
        "research",
        "cancel",
        spec_id,
        "--path",
        str(temp_repo),
        "--json",
        "--request-id",
        "cancel-once",
    ]
    with RuntimeStore(db) as store:

        def claim(digest: str) -> Any:
            claimed = store.claim_research_attempt(
                project_id=load_config(temp_repo).project_name,
                spec_id=spec_id,
                spec_sha=digest,
                base_oid="1" * 40,
                policy_sha="2" * 64,
                backend="local-sim",
                budget=ResearchBudget(wall_seconds=60, trials=1, parallelism=1),
                branch_name="fc/research-SPIKE-001",
                target_branch="main",
            )
            assert claimed is not None
            return claimed[1]

        original = claim("a" * 64)
        cancel = RuntimeStore.cancel_research_attempt_in_store

        def interrupt_after_cancel(self: RuntimeStore, **kwargs: Any) -> None:
            cancel(self, **kwargs)
            raise OSError("interrupted after cancel")

        with monkeypatch.context() as patch:
            patch.setattr(RuntimeStore, "cancel_research_attempt_in_store", interrupt_after_cancel)
            interrupted = CliRunner().invoke(app, args)
            assert interrupted.exit_code == 1
            assert "interrupted after cancel" in json.loads(interrupted.stdout)["error"]
        intent = store.get_intent_by_request_id(
            ControlIntentKind.RESEARCH_CANCEL, spec_id, "cancel-once"
        )
        assert intent is not None and intent.status == ControlIntentStatus.PENDING
        assert intent.payload["attempt_id"] == original.attempt_id
        assert intent.payload["epoch"] == original.epoch
        replacement = claim("b" * 64)
        replay = CliRunner().invoke(app, args)
        assert replay.exit_code == 0
        assert json.loads(replay.stdout)["intent_id"] == intent.id
        assert store.get_research_attempt(replacement.attempt_id).substate == "staging"


def test_feat_085_cli_research_policy_sha_show_preview_decide_cancel_and_guards(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI `research policy-sha|show|preview|decide|cancel` & alternate-path status guards."""
    import yaml
    from forgecruise.config import (
        ApprovalPolicyConfig,
        ControlPolicyConfig,
        ResearchPolicyConfig,
        local_overrides_path,
    )
    from forgecruise.models import SpecContract, SpecKind, SpecStatus, compute_spec_sha
    from forgecruise.research.models import (
        FeasibilityTask,
        ResearchBudget,
        ResearchContract,
        compute_research_policy_sha,
    )
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.store import RuntimeStore

    cli_runner = CliRunner()

    ext_docs = tmp_path / "ext-research-docs"
    ext_docs.mkdir()
    fake_bin = tmp_path / "fake_backend.sh"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    cfg = load_config(temp_repo).model_copy(
        update={
            "approval_policy": ApprovalPolicyConfig(bot_accounts=["fc-bot"]),
            "control_policy": ControlPolicyConfig(
                research_deciders=["alice"],
                research_operators=["bob"],
                require_actor=True,
            ),
            "research_policy": ResearchPolicyConfig(
                enabled=True,
                allowed_backends=["local-sim"],
                max_budget=ResearchBudget(wall_seconds=120, trials=10, parallelism=1),
                require_isolated_for_untrusted=False,
            ),
        }
    )
    save_config(temp_repo, cfg)
    local_overrides_path(temp_repo).write_text(
        yaml.safe_dump(
            {
                "research_policy": {
                    "experiments_docs_root": str(ext_docs),
                    "backend_bindings": {
                        "local-sim": {
                            "isolation_mode": "trusted_local",
                            "executable": str(fake_bin),
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    p_args = ["--path", str(temp_repo)]
    # 1. `forgecruise research policy-sha`
    psha_res = cli_runner.invoke(app, ["research", "policy-sha", "local-sim", *p_args, "--json"])
    assert psha_res.exit_code == 0, psha_res.stdout
    psha_data = json.loads(psha_res.stdout)
    loaded_cfg = load_config(temp_repo)
    expected_psha = compute_research_policy_sha(
        backend="local-sim", policy=loaded_cfg.research_policy
    )
    assert psha_data["policy_sha"] == expected_psha
    assert psha_data["allowed"] is True
    assert psha_data["has_binding"] is True

    # 2. Create DRAFT research SPIKE -> initial `spec ready` & `spec approve` succeed!
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spike = SpecContract(
        id="SPIKE-085",
        slug="cli-research",
        title="CLI research lifecycle",
        kind=SpecKind.SPIKE,
        status=SpecStatus.DRAFT,
        target_branch="main",
        spec_review=True,
        spec_approved=False,
        allowed_paths=["app/service.py"],
        research=ResearchContract(
            version=1,
            question="Does CLI closeout work?",
            backend="local-sim",
            policy_sha=expected_psha,
            budget=ResearchBudget(wall_seconds=60, trials=6, parallelism=1),
            task=FeasibilityTask(
                mode="C",
                baseline_h0="Baseline",
                intervention_h1="Candidate",
                falsifier="No gain",
                evaluation_plan_sha="a" * 64,
            ),
        ),
        body_markdown="## Goal\nTest research CLI.\n",
    )
    spec_store.save_spec(spike)
    assert cli_runner.invoke(app, ["spec", "ready", spike.id, *p_args]).exit_code == 0
    assert cli_runner.invoke(app, ["spec", "approve", spike.id, *p_args]).exit_code == 0
    assert spec_store.get_spec(spike.id).status == SpecStatus.READY

    # 3. Seed an audited Gate #5 attempt -> spec ready/approve/retarget/convert now rejected!
    with RuntimeStore(temp_repo / ".forgecruise" / "state" / "runtime.db") as store:
        claimed = store.claim_research_attempt(
            project_id=loaded_cfg.project_name,
            spec_id=spike.id,
            spec_sha=compute_spec_sha(spec_store.get_spec(spike.id)),
            base_oid="1" * 40,
            policy_sha=expected_psha,
            backend="local-sim",
            budget=ResearchBudget(wall_seconds=60, trials=6, parallelism=1),
            branch_name="fc/research-SPIKE-085",
            target_branch="main",
        )
        assert claimed is not None
        run, att = claimed
        store.record_research_audit_and_pause(
            attempt_id=att.attempt_id,
            epoch=att.epoch,
            run_id=run.id,
            project_id=loaded_cfg.project_name,
            spec_id=spike.id,
            owner=None,
            bundle_sha="b" * 64,
            audit_sha="c" * 64,
            auditor_report_sha="d" * 64,
            verdict_payload={
                "finding": "supported",
                "rationale": "Verified gain",
                "admissible_actions": ["PROMOTE", "REWRITE", "DROP", "DEFER"],
            },
            reason="Verified gain",
            suggested_cli="forgecruise research preview SPIKE-085 --action drop",
            finding="supported",
            admissible_actions=["PROMOTE", "REWRITE", "DROP", "DEFER"],
        )

    assert cli_runner.invoke(app, ["spec", "ready", spike.id, *p_args]).exit_code == 1
    assert cli_runner.invoke(app, ["spec", "approve", spike.id, *p_args]).exit_code == 1
    assert (
        cli_runner.invoke(
            app, ["spec", "retarget", spike.id, "--target-branch", "feat/x", *p_args]
        ).exit_code
        == 1
    )
    assert (
        cli_runner.invoke(app, ["spec", "convert", spike.id, "--to", "feat", *p_args]).exit_code
        == 1
    )

    # 4. `research show` & strictly non-mutating `research preview` (no SHA/revision required!)
    show_res = cli_runner.invoke(app, ["research", "show", spike.id, *p_args, "--json"])
    assert show_res.exit_code == 0, show_res.stdout
    show_data = json.loads(show_res.stdout)
    assert show_data["attempt"]["substate"] == "awaiting_decision"

    prev_res = cli_runner.invoke(
        app,
        [
            "research",
            "preview",
            spike.id,
            "--action",
            "defer",
            "--reason",
            "Wait for telemetry",
            *p_args,
            "--json",
        ],
    )
    assert prev_res.exit_code == 0, prev_res.stdout
    prev_data = json.loads(prev_res.stdout)
    assert prev_data["active_revision"] == 0
    assert prev_data["decision_sha"]

    # 5. Unauthorized actor & bot actor rejected; authorized `alice` succeeds with request-id replay
    bad_actor = cli_runner.invoke(
        app,
        [
            "research",
            "decide",
            spike.id,
            "--action",
            "defer",
            "--revision",
            "0",
            "--decision-sha",
            prev_data["decision_sha"],
            "--reason",
            "Wait for telemetry",
            "--actor",
            "bob",
            *p_args,
            "--json",
        ],
    )
    assert bad_actor.exit_code == 1
    commit = RuntimeStore.commit_research_decision

    def check_pinned_before_commit(self: RuntimeStore, **kwargs: Any) -> Any:
        with RuntimeStore(self.db_path, read_only=True) as reader:
            pending = reader.list_pending_intents()
            assert len(pending) == 1 and pending[0].request_id == "req-defer-1"
            assert pending[0].payload["decision_sha"] == prev_data["decision_sha"]
            assert pending[0].payload["revision"] == 0
        return commit(self, **kwargs)

    monkeypatch.setattr(RuntimeStore, "commit_research_decision", check_pinned_before_commit)
    ok_defer = cli_runner.invoke(
        app,
        [
            "research",
            "decide",
            spike.id,
            "--action",
            "defer",
            "--revision",
            "0",
            "--decision-sha",
            prev_data["decision_sha"],
            "--reason",
            "Wait for telemetry",
            "--actor",
            "alice",
            "--request-id",
            "req-defer-1",
            *p_args,
            "--json",
        ],
    )
    assert ok_defer.exit_code == 0, ok_defer.stdout
    assert json.loads(ok_defer.stdout)["revision"] == 1
    # Replay same request_id succeeds idempotently
    replay_defer = cli_runner.invoke(
        app,
        [
            "research",
            "decide",
            spike.id,
            "--action",
            "defer",
            "--revision",
            "0",
            "--decision-sha",
            prev_data["decision_sha"],
            "--reason",
            "Wait for telemetry",
            "--actor",
            "alice",
            "--request-id",
            "req-defer-1",
            *p_args,
            "--json",
        ],
    )
    assert replay_defer.exit_code == 0, replay_defer.stdout
    assert json.loads(replay_defer.stdout)["replayed"] is True

    # PROMOTE fails closed via CLI when --to is omitted or audit is incomplete
    bad_promote = cli_runner.invoke(
        app,
        [
            "research",
            "decide",
            spike.id,
            "--action",
            "promote",
            "--revision",
            "1",
            "--decision-sha",
            "a" * 64,
            "--actor",
            "alice",
            *p_args,
            "--json",
        ],
    )
    assert bad_promote.exit_code == 1
    assert "--to" in bad_promote.stdout or "--to" in bad_promote.stderr

    bad_promote_incomplete = cli_runner.invoke(
        app,
        [
            "research",
            "preview",
            spike.id,
            "--action",
            "promote",
            "--to",
            "feat",
            *p_args,
            "--json",
        ],
    )
    assert bad_promote_incomplete.exit_code == 1
    assert (
        "reusable_patch" in bad_promote_incomplete.stdout
        or "incomplete" in bad_promote_incomplete.stdout
    )

    from forgecruise.models import ControlIntentKind, ControlIntentStatus
    from forgecruise.scheduler import ProcessFileLock

    state = temp_repo / ".forgecruise" / "state"
    with RuntimeStore(state / "runtime.db") as store:
        pending = store.enqueue_intent(
            kind=ControlIntentKind.RESEARCH_CANCEL,
            spec_id=spike.id,
            payload={"attempt_id": "original", "epoch": 42},
            request_id="pending-cancel",
            actor="bob",
        )
        failed = store.enqueue_intent(
            kind=ControlIntentKind.RESEARCH_DECIDE,
            spec_id=spike.id,
            payload={"action": "DEFER", "decision_sha": prev_data["decision_sha"]},
            request_id="failed-defer",
            actor="alice",
        )
        store.complete_intent(failed.id, status=ControlIntentStatus.FAILED, error="already failed")

    def assert_replayed() -> None:
        replay = cli_runner.invoke(
            app,
            [
                "research",
                "cancel",
                spike.id,
                "--request-id",
                "pending-cancel",
                "--actor",
                "bob",
                *p_args,
                "--json",
            ],
        )
        assert replay.exit_code == 0
        payload = json.loads(replay.stdout)
        assert (
            payload["intent_id"],
            payload["status"],
            payload["attempt_id"],
            payload["epoch"],
        ) == (pending.id, "pending", "original", 42)
        failure = cli_runner.invoke(
            app,
            [
                "research",
                "decide",
                spike.id,
                "--action",
                "defer",
                "--revision",
                "0",
                "--decision-sha",
                prev_data["decision_sha"],
                "--actor",
                "alice",
                "--request-id",
                "failed-defer",
                *p_args,
                "--json",
            ],
        )
        assert failure.exit_code == 1
        assert json.loads(failure.stdout)["error"] == "already failed"

    assert_replayed()
    with ProcessFileLock(state / "orchestrator.lock", mode="daemon"):
        assert_replayed()
    with RuntimeStore(state / "runtime.db") as store:
        assert store.get_research_attempt(att.attempt_id).substate == "awaiting_decision"
        store.complete_intent(pending.id, status=ControlIntentStatus.FAILED, error="stale")

    # 6. `research cancel` enforces research_operators (`bob`) and rejects `alice`
    bad_cancel = cli_runner.invoke(
        app, ["research", "cancel", spike.id, "--actor", "alice", *p_args, "--json"]
    )
    assert bad_cancel.exit_code == 1
    ok_cancel = cli_runner.invoke(
        app,
        [
            "research",
            "cancel",
            spike.id,
            "--actor",
            "bob",
            "--reason",
            "operator stop",
            *p_args,
            "--json",
        ],
    )
    assert ok_cancel.exit_code == 0, ok_cancel.stdout
    assert json.loads(ok_cancel.stdout)["substate"] == "cancelled"

    # 7. Round 1 CLI hardening (f18/f20): clean --json errors, cross-spec --attempt, claim guard
    bad_req_id = cli_runner.invoke(
        app,
        [
            "research",
            "decide",
            spike.id,
            "--action",
            "drop",
            "--revision",
            "1",
            "--decision-sha",
            "a" * 64,
            "--actor",
            "alice",
            "--request-id",
            "   ",
            *p_args,
            "--json",
        ],
    )
    assert bad_req_id.exit_code == 1
    parsed_bad = json.loads(bad_req_id.stdout)
    assert parsed_bad.get("error")

    # Cross-spec --attempt rejected cleanly under --json
    other_spike = spec_store.create_spec(
        kind=SpecKind.SPIKE,
        slug="other-cli-spike",
        title="Other CLI Spike",
        target_branch="main",
        allowed_paths=["app/service.py"],
    )
    cross_cancel = cli_runner.invoke(
        app,
        [
            "research",
            "cancel",
            other_spike.id,
            "--attempt",
            att.attempt_id,
            "--actor",
            "bob",
            *p_args,
            "--json",
        ],
    )
    assert cross_cancel.exit_code == 1
    assert json.loads(cross_cancel.stdout).get("error")

    # Durable research_attempts blocks `spec claim` even if YAML `research:` is absent!
    stripped_spike = spec_store.create_spec(
        kind=SpecKind.SPIKE,
        slug="stripped-claim-spike",
        title="Stripped Claim Spike",
        target_branch="main",
        allowed_paths=["app/service.py"],
    )
    spec_store.mark_ready(stripped_spike.id)
    with RuntimeStore(temp_repo / ".forgecruise" / "state" / "runtime.db") as rw_store:
        rw_store.claim_research_attempt(
            project_id=loaded_cfg.project_name,
            spec_id=stripped_spike.id,
            spec_sha=compute_spec_sha(stripped_spike),
            base_oid="1" * 40,
            policy_sha=expected_psha,
            backend="local-sim",
            budget=ResearchBudget(wall_seconds=60, trials=6, parallelism=1),
            branch_name=f"fc/research-{stripped_spike.id}",
            target_branch="main",
        )
    blocked_claim = cli_runner.invoke(app, ["spec", "claim", stripped_spike.id, *p_args, "--json"])
    assert blocked_claim.exit_code == 1
    assert "research" in json.loads(blocked_claim.stdout)["error"].lower()


def test_feat_087_cli_research_promote_preview_without_sha_and_decide(
    temp_repo: Path, tmp_path: Path
) -> None:
    """CLI `research preview --action promote --to feat` (no SHA/rev) -> `decide` -> closed."""
    import hashlib
    import subprocess

    import yaml
    from forgecruise.config import (
        ControlPolicyConfig,
        ResearchPolicyConfig,
        local_overrides_path,
        specs_root_path,
    )
    from forgecruise.models import SpecContract, SpecKind, SpecStatus, compute_spec_sha
    from forgecruise.research.models import (
        FeasibilityTask,
        ResearchBudget,
        ResearchContract,
        compute_research_policy_sha,
    )
    from forgecruise.research.seed import persist_verified_seed_blob
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.store import RuntimeStore

    cli_runner = CliRunner()
    ext_docs = tmp_path / "ext-promote-docs"
    ext_docs.mkdir()
    fake_bin = tmp_path / "fake_backend.sh"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    cfg = load_config(temp_repo).model_copy(
        update={
            "control_policy": ControlPolicyConfig(
                research_deciders=["alice"],
                require_actor=True,
            ),
            "research_policy": ResearchPolicyConfig(
                enabled=True,
                allowed_backends=["local-sim"],
                max_budget=ResearchBudget(wall_seconds=120, trials=10, parallelism=1),
                require_isolated_for_untrusted=False,
            ),
        }
    )
    save_config(temp_repo, cfg)
    local_overrides_path(temp_repo).write_text(
        yaml.safe_dump(
            {
                "research_policy": {
                    "experiments_docs_root": str(ext_docs),
                    "backend_bindings": {
                        "local-sim": {
                            "isolation_mode": "trusted_local",
                            "executable": str(fake_bin),
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    loaded_cfg = load_config(temp_repo)
    policy_sha = compute_research_policy_sha(backend="local-sim", policy=loaded_cfg.research_policy)
    base_oid = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "rev-parse", "HEAD"],
        cwd=temp_repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # Build a real valid unified diff patch against app/service.py at base_oid
    orig_service = (temp_repo / "app" / "service.py").read_text(encoding="utf-8")
    (temp_repo / "app" / "service.py").write_text(
        orig_service + "\n# promoted seed improvement\n", encoding="utf-8"
    )
    patch_bytes = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "diff", "app/service.py"],
        cwd=temp_repo,
        check=True,
        capture_output=True,
    ).stdout
    (temp_repo / "app" / "service.py").write_text(orig_service, encoding="utf-8")
    patch_sha = hashlib.sha256(patch_bytes).hexdigest()

    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, loaded_cfg), repo_root=temp_repo)
    spike = SpecContract(
        id="SPIKE-087",
        slug="cli-clean-promote",
        title="CLI clean-seed promote test",
        kind=SpecKind.SPIKE,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=True,
        spec_approved=True,
        allowed_paths=["app/service.py"],
        research=ResearchContract(
            version=1,
            question="Does clean-seed promote work from CLI?",
            backend="local-sim",
            policy_sha=policy_sha,
            budget=ResearchBudget(wall_seconds=60, trials=4, parallelism=1),
            task=FeasibilityTask(
                mode="C",
                baseline_h0="baseline",
                intervention_h1="seed improvement",
                falsifier="effect <= 0",
                evaluation_plan_sha="a" * 64,
            ),
        ),
        body_markdown="## Goal\nCLI promote.\n",
    )
    spec_store.save_spec(spike)

    state_dir = temp_repo / ".forgecruise" / "state"
    with RuntimeStore(state_dir / "runtime.db") as store:
        claimed = store.claim_research_attempt(
            project_id=loaded_cfg.project_name,
            spec_id=spike.id,
            spec_sha=compute_spec_sha(spike),
            base_oid=base_oid,
            policy_sha=policy_sha,
            backend="local-sim",
            budget=ResearchBudget(wall_seconds=60, trials=4, parallelism=1),
            branch_name=f"fc/research-{spike.id}",
            target_branch="main",
        )
        assert claimed is not None
        run, att = claimed
        persist_verified_seed_blob(
            state_dir,
            attempt_id=att.attempt_id,
            seed_patch_sha=patch_sha,
            patch_bytes=patch_bytes,
        )
        store.record_research_audit_and_pause(
            attempt_id=att.attempt_id,
            epoch=att.epoch,
            run_id=run.id,
            project_id=loaded_cfg.project_name,
            spec_id=spike.id,
            owner=None,
            bundle_sha="b" * 64,
            audit_sha="c" * 64,
            auditor_report_sha="d" * 64,
            skeptic_report_sha="e" * 64,
            verdict_payload={
                "finding": "supported",
                "rationale": "Verified gain with 0-Lessons auditor and skeptic",
                "reusable_patch": True,
                "evidence_audit_complete": True,
                "finalist_patch_sha": patch_sha,
                "admissible_actions": ["PROMOTE", "REWRITE", "DROP", "DEFER"],
            },
            reason="Verified gain",
            suggested_cli=f"forgecruise research preview {spike.id} --action promote --to feat",
            finding="supported",
            admissible_actions=["PROMOTE", "REWRITE", "DROP", "DEFER"],
        )

    p_args = ["--path", str(temp_repo)]
    # Preview requires NO --revision or --decision-sha!
    prev_res = cli_runner.invoke(
        app,
        [
            "research",
            "preview",
            spike.id,
            "--action",
            "promote",
            "--to",
            "feat",
            "--reason",
            "Promote clean seed",
            *p_args,
            "--json",
        ],
    )
    assert prev_res.exit_code == 0, prev_res.stdout
    prev_data = json.loads(prev_res.stdout)
    assert prev_data["action"] == "PROMOTE"
    assert prev_data["reserved_spec_id"] == "FEAT-001"

    dec_res = cli_runner.invoke(
        app,
        [
            "research",
            "decide",
            spike.id,
            "--action",
            "promote",
            "--to",
            "feat",
            "--revision",
            str(prev_data["active_revision"]),
            "--decision-sha",
            prev_data["decision_sha"],
            "--reason",
            "Promote clean seed",
            "--actor",
            "alice",
            *p_args,
            "--json",
        ],
    )
    assert dec_res.exit_code == 0, dec_res.stdout
    dec_data = json.loads(dec_res.stdout)
    assert dec_data["created_spec_id"] == "FEAT-001"
    assert dec_data["run_phase"] == "research_closed"
    promoted_spec = spec_store.get_spec("FEAT-001")
    assert promoted_spec.seed_binding is not None
    assert promoted_spec.seed_binding.seed_patch_sha == patch_sha
    assert promoted_spec.spec_review is True and promoted_spec.spec_approved is False


def test_cli_spec_scope_flag_local_config_env_owner_isolation_and_fail_closed(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    import yaml

    monkeypatch.delenv(ENV_OWNER, raising=False)
    monkeypatch.delenv(ENV_SPEC_SCOPE, raising=False)

    # 1. Sequential default remains untouched; explicit --scope works; --id + --scope rejected
    seq_repo = git_repo_factory(tmp_path / "seq-scope-repo")
    p_seq = ["--path", str(seq_repo)]
    save_config(seq_repo, ProjectConfig(project_name="seq-scope", default_branch="main"))

    res_seq = cli_runner.invoke(app, ["spec", "new", "feat", "solo-one", *p_seq, "--json"])
    assert res_seq.exit_code == 0, res_seq.stdout
    assert json.loads(res_seq.stdout)["id"] == "FEAT-001"

    # Local spec_id_scope does not break sequential repos when --scope is not explicitly passed
    local_overrides_path(seq_repo).write_text(
        yaml.safe_dump({"spec_id_scope": "ds"}), encoding="utf-8"
    )
    res_seq2 = cli_runner.invoke(app, ["spec", "new", "feat", "solo-two", *p_seq, "--json"])
    assert res_seq2.exit_code == 0, res_seq2.stdout
    assert json.loads(res_seq2.stdout)["id"] == "FEAT-002"

    res_seq_override = cli_runner.invoke(
        app, ["spec", "new", "feat", "explicit-scope", "--scope", "ds", *p_seq, "--json"]
    )
    assert res_seq_override.exit_code == 0, res_seq_override.stdout
    assert json.loads(res_seq_override.stdout)["id"] == "FEAT-DS-001"

    res_both = cli_runner.invoke(
        app,
        [
            "spec",
            "new",
            "feat",
            "conflict",
            "--id",
            "FEAT-DS-009",
            "--scope",
            "ds",
            *p_seq,
            "--json",
        ],
    )
    assert res_both.exit_code == 1
    assert "spec_id" in json.loads(res_both.stdout)["error"]

    # 2. Scoped strategy with non-ASCII git user.name fails closed until configured
    scoped_repo = git_repo_factory(tmp_path / "scoped-cli-repo")
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "config", "user.name", "张三"],
        cwd=scoped_repo,
        check=True,
        capture_output=True,
        text=True,
    )
    p_scoped = ["--path", str(scoped_repo)]
    save_config(
        scoped_repo,
        ProjectConfig(
            project_name="scoped-cli",
            default_branch="main",
            spec_id_strategy=SpecIdStrategy.SCOPED,
        ),
    )

    fail_new = cli_runner.invoke(app, ["spec", "new", "feat", "no-scope", *p_scoped, "--json"])
    assert fail_new.exit_code == 1
    fail_err = json.loads(fail_new.stdout)["error"]
    assert "--scope <TOKEN>" in fail_err
    assert "FORGECRUISE_SPEC_SCOPE" in fail_err
    assert ".forgecruise/local.yaml" in fail_err

    fail_promote = cli_runner.invoke(
        app, ["spec", "promote", "feat/demo", "--into", "main", *p_scoped, "--json"]
    )
    assert fail_promote.exit_code == 1
    assert "spec_id_scope" in json.loads(fail_promote.stdout)["error"]

    # 3. Machine-local `.forgecruise/local.yaml` spec_id_scope unblocks self (new & promote)
    local_overrides_path(scoped_repo).write_text(
        yaml.safe_dump({"spec_id_scope": "ds"}), encoding="utf-8"
    )
    ok_local = cli_runner.invoke(app, ["spec", "new", "feat", "from-local", *p_scoped, "--json"])
    assert ok_local.exit_code == 0, ok_local.stdout
    local_data = json.loads(ok_local.stdout)
    assert local_data["id"] == "FEAT-DS-001"
    assert local_data["owner"] == "张三"

    ok_promote_local = cli_runner.invoke(
        app, ["spec", "promote", "feat/demo", "--into", "main", *p_scoped, "--json"]
    )
    assert ok_promote_local.exit_code == 0, ok_promote_local.stdout
    assert json.loads(ok_promote_local.stdout)["id"] == "PROMOTE-DS-001"

    # Explicit --id still works even when local spec_id_scope is set
    ok_explicit_id = cli_runner.invoke(
        app,
        ["spec", "new", "fix", "explicit-id", "--id", "FIX-CUSTOM-009", *p_scoped, "--json"],
    )
    assert ok_explicit_id.exit_code == 0, ok_explicit_id.stdout
    assert json.loads(ok_explicit_id.stdout)["id"] == "FIX-CUSTOM-009"

    # Simultaneous --id and --scope on spec promote fails closed
    promo_both = cli_runner.invoke(
        app,
        [
            "spec",
            "promote",
            "feat/demo-2",
            "--into",
            "main",
            "--id",
            "PROMOTE-DS-099",
            "--scope",
            "ds",
            *p_scoped,
            "--json",
        ],
    )
    assert promo_both.exit_code == 1
    assert "spec_id" in json.loads(promo_both.stdout)["error"]

    # 4. Explicit --owner <other> does NOT stamp local spec_id_scope onto teammate's Spec
    other_ascii = cli_runner.invoke(
        app,
        ["spec", "new", "feat", "for-alice", "--owner", "alice", *p_scoped, "--json"],
    )
    assert other_ascii.exit_code == 0, other_ascii.stdout
    other_data = json.loads(other_ascii.stdout)
    assert other_data["id"] == "FEAT-ALICE-001"
    assert other_data["owner"] == "alice"

    other_promo = cli_runner.invoke(
        app,
        [
            "spec",
            "promote",
            "feat/alice-branch",
            "--into",
            "main",
            "--owner",
            "alice",
            *p_scoped,
            "--json",
        ],
    )
    assert other_promo.exit_code == 0, other_promo.stdout
    assert json.loads(other_promo.stdout)["id"] == "PROMOTE-ALICE-001"

    other_non_ascii_fail = cli_runner.invoke(
        app,
        ["spec", "new", "feat", "for-lisi", "--owner", "李四", *p_scoped, "--json"],
    )
    assert other_non_ascii_fail.exit_code == 1

    other_non_ascii_scoped = cli_runner.invoke(
        app,
        [
            "spec",
            "new",
            "feat",
            "for-lisi-scoped",
            "--owner",
            "李四",
            "--scope",
            "lisi",
            *p_scoped,
            "--json",
        ],
    )
    assert other_non_ascii_scoped.exit_code == 0, other_non_ascii_scoped.stdout
    assert json.loads(other_non_ascii_scoped.stdout)["id"] == "FEAT-LISI-001"

    # 5. FORGECRUISE_SPEC_SCOPE overrides local.yaml; invalid env exits with config error (2)
    monkeypatch.setenv(ENV_SPEC_SCOPE, "env1")
    ok_env = cli_runner.invoke(app, ["spec", "new", "perf", "from-env", *p_scoped, "--json"])
    assert ok_env.exit_code == 0, ok_env.stdout
    assert json.loads(ok_env.stdout)["id"] == "PERF-ENV1-001"

    # Explicit --scope takes precedence over FORGECRUISE_SPEC_SCOPE
    ok_flag = cli_runner.invoke(
        app, ["spec", "new", "perf", "from-flag", "--scope", "cli2", *p_scoped, "--json"]
    )
    assert ok_flag.exit_code == 0, ok_flag.stdout
    assert json.loads(ok_flag.stdout)["id"] == "PERF-CLI2-001"

    monkeypatch.setenv(ENV_SPEC_SCOPE, "ß")
    bad_env_res = cli_runner.invoke(app, ["spec", "new", "fix", "bad-env", *p_scoped, "--json"])
    assert bad_env_res.exit_code == 2
    assert ENV_SPEC_SCOPE in json.loads(bad_env_res.stdout)["error"]


def test_cli_domain_registration_order_help_panels_and_isolation() -> None:
    """Decomposed CLI preserves exact registration order, help panels, and module isolation."""
    import importlib

    from forgecruise.cli import _common, harness, research, run, spec
    from forgecruise.cli.solo import PANEL_CORE_SOLO

    cli_main = importlib.import_module("forgecruise.cli.main")

    # 1. Domain modules share `_resource_lock` via `_common` and never import `main`.
    for mod in (_common, spec, run, harness, research):
        mod_file = Path(str(mod.__file__))
        source = mod_file.read_text(encoding="utf-8")
        assert "forgecruise.cli.main" not in source, f"{mod.__name__} must not import cli.main"
    assert research._resource_lock is _common._resource_lock

    # 2. Exact top-level command & group registration order and help panels.
    assert [(cmd.name, cmd.rich_help_panel) for cmd in cli_main.app.registered_commands] == [
        ("do", PANEL_CORE_SOLO),
        ("tasks", PANEL_CORE_SOLO),
        ("diff", PANEL_CORE_SOLO),
        ("merge", PANEL_CORE_SOLO),
        ("drop", PANEL_CORE_SOLO),
        ("init", _common.PANEL_SPEC_QUALITY),
        ("doctor", _common.PANEL_SPEC_QUALITY),
        ("serve", _common.PANEL_MULTI_TEAM),
        ("verify", _common.PANEL_SPEC_QUALITY),
        ("review", _common.PANEL_SPEC_QUALITY),
    ]
    assert [(grp.name, grp.rich_help_panel) for grp in cli_main.app.registered_groups] == [
        ("spec", _common.PANEL_SPEC_QUALITY),
        ("check", _common.PANEL_SPEC_QUALITY),
        ("run", _common.PANEL_SPEC_QUALITY),
        ("pr", _common.PANEL_SPEC_QUALITY),
        ("research", _common.PANEL_SPEC_QUALITY),
        ("workspace", _common.PANEL_MULTI_TEAM),
        ("project", _common.PANEL_MULTI_TEAM),
        ("harness", _common.PANEL_MULTI_TEAM),
        ("lesson", _common.PANEL_MULTI_TEAM),
        ("bot", _common.PANEL_MULTI_TEAM),
        ("db", _common.PANEL_MULTI_TEAM),
    ]
    assert [cmd.name for cmd in cli_main.research_app.registered_commands] == [
        "policy-sha",
        "show",
        "preview",
        "cancel",
        "decide",
    ]

    # 3. `--help` renders all three progressive help panels and `research` subcommands.
    root_help = cli_runner.invoke(app, ["--help"])
    assert root_help.exit_code == 0
    for panel in (PANEL_CORE_SOLO, _common.PANEL_SPEC_QUALITY, _common.PANEL_MULTI_TEAM):
        assert panel in root_help.stdout
    research_help = cli_runner.invoke(app, ["research", "--help"])
    assert research_help.exit_code == 0
    for sub in ("policy-sha", "show", "preview", "cancel", "decide"):
        assert sub in research_help.stdout


def test_cli_research_queued_vs_direct_control_actor_auth_and_replay(
    temp_repo: Path, tmp_path: Path
) -> None:
    """Verify research CLI evidence output, actor auth, request replay, and queued vs direct."""
    import yaml
    from forgecruise.config import ControlPolicyConfig, ResearchPolicyConfig
    from forgecruise.models import (
        ControlIntentKind,
        ControlIntentStatus,
        SpecContract,
        SpecKind,
        SpecStatus,
        compute_spec_sha,
    )
    from forgecruise.research.models import (
        FeasibilityTask,
        ResearchBudget,
        ResearchContract,
        compute_research_policy_sha,
    )
    from forgecruise.scheduler import ProcessFileLock
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.store import RuntimeStore

    ext_docs = tmp_path / "ext-research-queued-docs"
    ext_docs.mkdir()
    fake_bin = tmp_path / "fake_backend.sh"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    cfg = load_config(temp_repo).model_copy(
        update={
            "control_policy": ControlPolicyConfig(
                research_deciders=["alice"],
                research_operators=["bob"],
                require_actor=True,
            ),
            "research_policy": ResearchPolicyConfig(
                enabled=True,
                allowed_backends=["local-sim"],
                max_budget=ResearchBudget(wall_seconds=120, trials=8, parallelism=1),
                require_isolated_for_untrusted=False,
            ),
        }
    )
    save_config(temp_repo, cfg)
    local_overrides_path(temp_repo).write_text(
        yaml.safe_dump(
            {
                "research_policy": {
                    "experiments_docs_root": str(ext_docs),
                    "backend_bindings": {
                        "local-sim": {
                            "isolation_mode": "trusted_local",
                            "executable": str(fake_bin),
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    loaded_cfg = load_config(temp_repo)
    policy_sha = compute_research_policy_sha(backend="local-sim", policy=loaded_cfg.research_policy)
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spike = SpecContract(
        id="SPIKE-091",
        slug="cli-queued-vs-direct",
        title="Queued vs direct research control",
        kind=SpecKind.SPIKE,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=True,
        spec_approved=True,
        allowed_paths=["app/service.py"],
        research=ResearchContract(
            version=1,
            question="Does queued control match direct control semantics?",
            backend="local-sim",
            policy_sha=policy_sha,
            budget=ResearchBudget(wall_seconds=60, trials=4, parallelism=1),
            task=FeasibilityTask(
                mode="C",
                baseline_h0="Baseline",
                intervention_h1="Intervention",
                falsifier="No measurable improvement",
                evaluation_plan_sha="a" * 64,
            ),
        ),
        body_markdown="## Goal\nVerify queued vs direct research CLI.\n",
    )
    spec_store.save_spec(spike)

    state_dir = temp_repo / ".forgecruise" / "state"
    with RuntimeStore(state_dir / "runtime.db") as store:
        claimed = store.claim_research_attempt(
            project_id=loaded_cfg.project_name,
            spec_id=spike.id,
            spec_sha=compute_spec_sha(spike),
            base_oid="1" * 40,
            policy_sha=policy_sha,
            backend="local-sim",
            budget=ResearchBudget(wall_seconds=60, trials=4, parallelism=1),
            branch_name=f"fc/research-{spike.id}",
            target_branch="main",
        )
        assert claimed is not None
        run, att = claimed
        store.record_research_audit_and_pause(
            attempt_id=att.attempt_id,
            epoch=att.epoch,
            run_id=run.id,
            project_id=loaded_cfg.project_name,
            spec_id=spike.id,
            owner=None,
            bundle_sha="b" * 64,
            audit_sha="c" * 64,
            auditor_report_sha="d" * 64,
            verdict_payload={
                "finding": "supported",
                "rationale": "Audited evidence",
                "admissible_actions": ["DROP", "DEFER"],
            },
            reason="Audited evidence",
            suggested_cli=f"forgecruise research preview {spike.id} --action defer",
            finding="supported",
            admissible_actions=["DROP", "DEFER"],
        )

    p_args = ["--path", str(temp_repo)]

    # 1. Unchanged evidence output via `show` and non-mutating `preview`
    show_res = cli_runner.invoke(app, ["research", "show", spike.id, *p_args, "--json"])
    assert show_res.exit_code == 0, show_res.stdout
    show_data = json.loads(show_res.stdout)
    assert show_data["spec_id"] == spike.id
    assert show_data["attempt"]["attempt_id"] == att.attempt_id
    assert show_data["attempt"]["substate"] == "awaiting_decision"
    assert show_data["attempt"]["admissible_actions"] == ["DROP", "DEFER"]

    prev_res = cli_runner.invoke(
        app,
        [
            "research",
            "preview",
            spike.id,
            "--action",
            "defer",
            "--reason",
            "Hold for review",
            *p_args,
            "--json",
        ],
    )
    assert prev_res.exit_code == 0, prev_res.stdout
    prev_data = json.loads(prev_res.stdout)
    assert prev_data["active_revision"] == 0
    decision_sha = prev_data["decision_sha"]

    # 2. Queued daemon control: actor auth enforced, intents enqueued & replayed without mutating
    with ProcessFileLock(state_dir / "orchestrator.lock", mode="daemon"):
        unauth_decide = cli_runner.invoke(
            app,
            [
                "research",
                "decide",
                spike.id,
                "--action",
                "defer",
                "--revision",
                "0",
                "--decision-sha",
                decision_sha,
                "--reason",
                "Hold for review",
                "--actor",
                "bob",
                *p_args,
                "--json",
            ],
        )
        assert unauth_decide.exit_code == 1

        q_decide = cli_runner.invoke(
            app,
            [
                "research",
                "decide",
                spike.id,
                "--action",
                "defer",
                "--revision",
                "0",
                "--decision-sha",
                decision_sha,
                "--reason",
                "Hold for review",
                "--actor",
                "alice",
                "--request-id",
                "req-q-decide-1",
                *p_args,
                "--json",
            ],
        )
        assert q_decide.exit_code == 0, q_decide.stdout
        q_decide_data = json.loads(q_decide.stdout)
        assert q_decide_data["ok"] is True
        assert q_decide_data["accepted"] is True
        assert q_decide_data["status"] == ControlIntentStatus.PENDING.value
        assert q_decide_data["decision_sha"] == decision_sha

        q_decide_replay = cli_runner.invoke(
            app,
            [
                "research",
                "decide",
                spike.id,
                "--action",
                "defer",
                "--revision",
                "0",
                "--decision-sha",
                decision_sha,
                "--reason",
                "Hold for review",
                "--actor",
                "alice",
                "--request-id",
                "req-q-decide-1",
                *p_args,
                "--json",
            ],
        )
        assert q_decide_replay.exit_code == 0, q_decide_replay.stdout
        q_decide_replay_data = json.loads(q_decide_replay.stdout)
        assert q_decide_replay_data["replayed"] is True
        assert q_decide_replay_data["intent_id"] == q_decide_data["intent_id"]

        unauth_cancel = cli_runner.invoke(
            app, ["research", "cancel", spike.id, "--actor", "alice", *p_args, "--json"]
        )
        assert unauth_cancel.exit_code == 1

        q_cancel = cli_runner.invoke(
            app,
            [
                "research",
                "cancel",
                spike.id,
                "--actor",
                "bob",
                "--reason",
                "Queued operator stop",
                "--request-id",
                "req-q-cancel-1",
                *p_args,
                "--json",
            ],
        )
        assert q_cancel.exit_code == 0, q_cancel.stdout
        q_cancel_data = json.loads(q_cancel.stdout)
        assert q_cancel_data["ok"] is True
        assert q_cancel_data["accepted"] is True
        assert q_cancel_data["status"] == ControlIntentStatus.PENDING.value
        assert q_cancel_data["attempt_id"] == att.attempt_id
        assert q_cancel_data["epoch"] == att.epoch

    with RuntimeStore(state_dir / "runtime.db") as store:
        pending = store.list_pending_intents()
        assert {item.kind for item in pending} == {
            ControlIntentKind.RESEARCH_DECIDE,
            ControlIntentKind.RESEARCH_CANCEL,
        }
        assert store.get_research_attempt(att.attempt_id).substate == "awaiting_decision"
        for item in pending:
            store.complete_intent(item.id, status=ControlIntentStatus.APPLIED)

    # 3. Direct control (unlocked): applies immediately and replays cleanly on same request-id
    direct_decide = cli_runner.invoke(
        app,
        [
            "research",
            "decide",
            spike.id,
            "--action",
            "defer",
            "--revision",
            "0",
            "--decision-sha",
            decision_sha,
            "--reason",
            "Hold for review",
            "--actor",
            "alice",
            "--request-id",
            "req-direct-decide-1",
            *p_args,
            "--json",
        ],
    )
    assert direct_decide.exit_code == 0, direct_decide.stdout
    assert json.loads(direct_decide.stdout)["revision"] == 1

    direct_replay = cli_runner.invoke(
        app,
        [
            "research",
            "decide",
            spike.id,
            "--action",
            "defer",
            "--revision",
            "0",
            "--decision-sha",
            decision_sha,
            "--reason",
            "Hold for review",
            "--actor",
            "alice",
            "--request-id",
            "req-direct-decide-1",
            *p_args,
            "--json",
        ],
    )
    assert direct_replay.exit_code == 0, direct_replay.stdout
    assert json.loads(direct_replay.stdout)["replayed"] is True

    direct_cancel = cli_runner.invoke(
        app,
        [
            "research",
            "cancel",
            spike.id,
            "--actor",
            "bob",
            "--reason",
            "Direct stop",
            "--request-id",
            "req-direct-cancel-1",
            *p_args,
            "--json",
        ],
    )
    assert direct_cancel.exit_code == 0, direct_cancel.stdout
    assert json.loads(direct_cancel.stdout)["substate"] == "cancelled"
