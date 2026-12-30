"""Unit tests for FEAT-063: VerifyContext, verify_profiles, and verify_env_passthrough."""

from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest
import yaml
from forgecruise.ade.orca import OrcaCLIClient, OrcaWorktreeSandbox
from forgecruise.cli.main import app
from forgecruise.config import (
    ConfigError,
    HostAuthConfig,
    LocalOverridesConfig,
    ProjectConfig,
    SandboxKind,
    VerifyProfileRule,
    WorkspaceConfig,
    WorkspaceContext,
    WorkspaceMode,
    load_config,
    load_workspace_project_context,
    local_overrides_path,
    project_config_path,
    project_dir_path,
    save_config,
    save_workspace_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.engine._helpers import (
    call_with_optional_stop_event,
    match_verify_profile,
    resolve_fast_verify_cmd,
    resolve_verify_cmd,
    resolve_verify_timeout_sec,
)
from forgecruise.engine._merge_trial import run_trial_merge_verify
from forgecruise.factory import build_sandbox
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    BaseSyncStrategy,
    CommandExecutionResult,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
    StepKind,
    compute_spec_sha,
)
from forgecruise.ports import VerifyContext as PortsVerifyContext
from forgecruise.repos import RepoManager
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import (
    BoundedSubprocessResult,
    GitWorktreeSandbox,
    VerifyContext,
    WorkspaceError,
    build_sanitized_env,
)
from typer.testing import CliRunner


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _create_branch(repo: Path, branch: str, base: str = "main") -> None:
    _git(repo, "branch", branch, base)


def _commit_file(repo: Path, branch: str, rel_path: str, content: str, msg: str) -> str:
    cur = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    try:
        _git(repo, "checkout", branch)
        p = repo / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        _git(repo, "add", rel_path)
        _git(repo, "commit", "-m", msg)
        return _git(repo, "rev-parse", "HEAD")
    finally:
        _git(repo, "checkout", cur)


def _env_dump_cmd(keys: list[str]) -> str:
    keys_json = json.dumps(keys)
    return (
        f"python3 -c 'import json, os; "
        f"keys = {keys_json}; "
        f"print(json.dumps({{k: os.environ.get(k) for k in keys}}, sort_keys=True))'"
    )


_CONTEXT_ENV_KEYS = [
    "FORGECRUISE_TARGET_BRANCH",
    "FORGECRUISE_BASE_SHA",
    "FORGECRUISE_HEAD_SHA",
    "FORGECRUISE_SPEC_ID",
    "FORGECRUISE_SPEC_KIND",
    "FORGECRUISE_VERIFY_STAGE",
    "FORGECRUISE_VERIFY_PROFILE",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
]


# ---------------------------------------------------------------------------
# 1. VerifyContext injection, omission, control-char guards, and trial-merge pinning
# ---------------------------------------------------------------------------


def test_verify_context_is_frozen_reexported_and_injects_or_omits_fields(
    temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert PortsVerifyContext is VerifyContext
    ctx = VerifyContext(
        target_branch="release/v1",
        base_sha="a" * 40,
        head_sha="b" * 40,
        spec_id="FEAT-063",
        spec_kind="feat",
        verify_stage="dispatch",
        verify_profile="release",
    )
    with pytest.raises(FrozenInstanceError):
        ctx.verify_stage = "converge"  # type: ignore[misc]

    # Spoofed host FORGECRUISE_* env vars must NEVER leak when fields are None
    monkeypatch.setenv("FORGECRUISE_TARGET_BRANCH", "spoofed-branch")
    monkeypatch.setenv("FORGECRUISE_VERIFY_PROFILE", "spoofed-profile")
    monkeypatch.setenv("FORGECRUISE_VERIFY_STAGE", "spoofed-stage")

    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=[])
    wt, _base = sandbox.prepare_worktree("FEAT-063", "fc/FEAT-063-ctx", "main")
    try:
        cmd = _env_dump_cmd(_CONTEXT_ENV_KEYS)
        # Full context
        res_full = sandbox.run_verify(wt, cmd, verify_context=ctx)
        assert res_full.succeeded, res_full.stderr
        env_full = json.loads(res_full.stdout)
        assert env_full == {
            "FORGECRUISE_TARGET_BRANCH": "release/v1",
            "FORGECRUISE_BASE_SHA": "a" * 40,
            "FORGECRUISE_HEAD_SHA": "b" * 40,
            "FORGECRUISE_SPEC_ID": "FEAT-063",
            "FORGECRUISE_SPEC_KIND": "feat",
            "FORGECRUISE_VERIFY_STAGE": "dispatch",
            "FORGECRUISE_VERIFY_PROFILE": "release",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }

        # Partial context: None fields are omitted (not exported as empty strings)
        partial = VerifyContext(spec_id="FIX-001", verify_stage="cli", verify_profile=None)
        res_partial = sandbox.run_verify(wt, cmd, verify_context=partial)
        assert res_partial.succeeded, res_partial.stderr
        env_partial = json.loads(res_partial.stdout)
        assert env_partial["FORGECRUISE_SPEC_ID"] == "FIX-001"
        assert env_partial["FORGECRUISE_VERIFY_STAGE"] == "cli"
        assert env_partial["FORGECRUISE_TARGET_BRANCH"] is None
        assert env_partial["FORGECRUISE_BASE_SHA"] is None
        assert env_partial["FORGECRUISE_HEAD_SHA"] is None
        assert env_partial["FORGECRUISE_SPEC_KIND"] is None
        assert env_partial["FORGECRUISE_VERIFY_PROFILE"] is None
        assert env_partial["GIT_CONFIG_GLOBAL"] == "/dev/null"
        assert env_partial["GIT_CONFIG_NOSYSTEM"] == "1"

        # Control characters and NUL bytes in VerifyContext values fail closed
        for bad_val in ("branch\x00bad", "branch\nbad", "branch\rbad", "branch\x1bbad", "bad\x7f"):
            with pytest.raises(WorkspaceError, match="FORGECRUISE_TARGET_BRANCH"):
                sandbox.run_verify(wt, cmd, verify_context=VerifyContext(target_branch=bad_val))
    finally:
        sandbox.cleanup_worktree(wt)


def test_trial_merge_paths_pin_input_head_target_sha_and_merge_trial_stage(
    temp_repo: Path,
) -> None:
    _create_branch(temp_repo, "feat/tm")
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=[])
    wt, base_sha = sandbox.prepare_worktree("FIX-101", "fc/FIX-101-tm", "feat/tm")
    try:
        (wt / "app" / "cand.py").write_text("CAND = 1\n", encoding="utf-8")
        cand_head = sandbox.commit_all(wt, "fix: candidate")

        probe_cmd = (
            "python3 -c 'import json, os, subprocess; "
            'git_head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(); '
            'keys = ["FORGECRUISE_TARGET_BRANCH", "FORGECRUISE_BASE_SHA", "FORGECRUISE_HEAD_SHA", '
            '"FORGECRUISE_SPEC_ID", "FORGECRUISE_SPEC_KIND", "FORGECRUISE_VERIFY_STAGE", '
            '"FORGECRUISE_VERIFY_PROFILE"]; '
            'data = {k: os.environ.get(k) for k in keys}; data["GIT_HEAD"] = git_head; '
            "print(json.dumps(data, sort_keys=True))'"
        )
        ctx = VerifyContext(
            target_branch="wrong-branch",
            base_sha="0" * 40,
            head_sha="1" * 40,
            spec_id="FIX-101",
            spec_kind="fix",
            verify_profile="tm-prof",
        )

        # 1. Ancestor fast path (target_sha is already an ancestor of cand_head)
        res_fast = sandbox.run_verify_with_trial_merge(wt, "feat/tm", probe_cmd, verify_context=ctx)
        assert res_fast.succeeded, res_fast.stderr
        env_fast = json.loads(res_fast.stdout)
        assert env_fast["FORGECRUISE_TARGET_BRANCH"] == "feat/tm"
        assert env_fast["FORGECRUISE_BASE_SHA"] == base_sha
        assert env_fast["FORGECRUISE_HEAD_SHA"] == cand_head
        assert env_fast["FORGECRUISE_SPEC_ID"] == "FIX-101"
        assert env_fast["FORGECRUISE_SPEC_KIND"] == "fix"
        assert env_fast["FORGECRUISE_VERIFY_STAGE"] == "merge_trial"
        assert env_fast["FORGECRUISE_VERIFY_PROFILE"] == "tm-prof"

        # 2. Diverged target branch -> synthetic detached trial-merge commit
        new_target_sha = _commit_file(
            temp_repo, "feat/tm", "app/other.py", "OTHER = 2\n", "feat: advance target"
        )
        res_merge = sandbox.run_verify_with_trial_merge(
            wt, "feat/tm", probe_cmd, verify_context=ctx
        )
        assert res_merge.succeeded, res_merge.stderr
        env_merge = json.loads(res_merge.stdout)
        assert env_merge["FORGECRUISE_TARGET_BRANCH"] == "feat/tm"
        assert env_merge["FORGECRUISE_BASE_SHA"] == new_target_sha
        # Must report input candidate head_sha, NOT the synthetic detached trial-merge HEAD!
        assert env_merge["FORGECRUISE_HEAD_SHA"] == cand_head
        assert env_merge["GIT_HEAD"] != cand_head
        assert env_merge["FORGECRUISE_VERIFY_STAGE"] == "merge_trial"
        assert env_merge["FORGECRUISE_VERIFY_PROFILE"] == "tm-prof"

        # 3. Direct run_detached_trial_merge_verify with verify_context=None defaults merge_trial
        res_det = sandbox.run_detached_trial_merge_verify(
            cand_head, new_target_sha, "feat/tm", probe_cmd
        )
        assert res_det.succeeded, res_det.stderr
        env_det = json.loads(res_det.stdout)
        assert env_det["FORGECRUISE_TARGET_BRANCH"] == "feat/tm"
        assert env_det["FORGECRUISE_BASE_SHA"] == new_target_sha
        assert env_det["FORGECRUISE_HEAD_SHA"] == cand_head
        assert env_det["FORGECRUISE_VERIFY_STAGE"] == "merge_trial"
        assert env_det["FORGECRUISE_SPEC_ID"] is None
        assert env_det["FORGECRUISE_VERIFY_PROFILE"] is None
    finally:
        sandbox.cleanup_worktree(wt)


def test_custom_mock_sandboxes_invoked_exactly_once_with_filtered_kwargs(
    temp_repo: Path,
) -> None:
    calls_minimal: list[tuple[Path, str]] = []
    calls_stop_only: list[tuple[Path, str, Any]] = []

    class _MinimalSandbox(GitWorktreeSandbox):
        def run_verify(self, worktree_path: Path, verify_cmd: str) -> CommandExecutionResult:  # type: ignore[override]
            calls_minimal.append((worktree_path, verify_cmd))
            return CommandExecutionResult(command=verify_cmd, exit_code=0, duration_ms=1)

    class _StopOnlySandbox(GitWorktreeSandbox):
        def run_verify(  # type: ignore[override]
            self,
            worktree_path: Path,
            verify_cmd: str,
            *,
            stop_event: threading.Event | None = None,
        ) -> CommandExecutionResult:
            calls_stop_only.append((worktree_path, verify_cmd, stop_event))
            return CommandExecutionResult(command=verify_cmd, exit_code=0, duration_ms=1)

    ev = threading.Event()
    ctx = VerifyContext(spec_id="FIX-1", verify_stage="dispatch")

    sb_min = _MinimalSandbox(temp_repo, protected_paths=[])
    res1 = sb_min._invoke_run_verify(
        temp_repo, "true", stop_event=ev, verify_context=ctx, timeout_sec=60
    )
    assert res1.succeeded and len(calls_minimal) == 1

    res2 = call_with_optional_stop_event(
        sb_min.run_verify, temp_repo, "true", stop_event=ev, verify_context=ctx, timeout_sec=60
    )
    assert res2.succeeded and len(calls_minimal) == 2

    sb_stop = _StopOnlySandbox(temp_repo, protected_paths=[])
    res3 = sb_stop._invoke_run_verify(
        temp_repo, "true", stop_event=ev, verify_context=ctx, timeout_sec=60
    )
    assert res3.succeeded and len(calls_stop_only) == 1
    assert calls_stop_only[0][2] is ev

    res4 = call_with_optional_stop_event(
        sb_stop.run_verify, temp_repo, "true", stop_event=ev, verify_context=ctx, timeout_sec=60
    )
    assert res4.succeeded and len(calls_stop_only) == 2
    assert calls_stop_only[1][2] is ev


# ---------------------------------------------------------------------------
# 2. Branch-aware verify_profiles precedence, timeout clamping, and CLI/engine wiring
# ---------------------------------------------------------------------------


def test_verify_profiles_precedence_fnmatchcase_and_timeout_budget_clamping(
    temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = ProjectConfig(
        default_verify_cmd="proj-default",
        dispatch_verify_cmd="proj-dispatch",
        converge_verify_cmd="proj-converge",
        fast_verify_cmd="proj-fast",
        verify_timeout_sec=300,
        verify_total_budget_sec=120,
        verify_profiles=[
            VerifyProfileRule(
                name="release-exact",
                branches=["release/1.*"],
                default_verify_cmd="rel1-default",
                dispatch_verify_cmd="rel1-dispatch",
                converge_verify_cmd="rel1-converge",
                fast_verify_cmd="rel1-fast",
                timeout_sec=900,
            ),
            VerifyProfileRule(
                name="release-broad",
                branches=["release/*"],
                default_verify_cmd="rel-broad-default",
                timeout_sec=600,
            ),
        ],
    )

    spec_rel1 = SpecContract(
        id="FEAT-001", kind=SpecKind.FEAT, slug="r1", title="R1", target_branch="release/1.2"
    )
    spec_rel2 = SpecContract(
        id="FEAT-002", kind=SpecKind.FEAT, slug="r2", title="R2", target_branch="release/2.0"
    )
    spec_upper = SpecContract(
        id="FEAT-003", kind=SpecKind.FEAT, slug="up", title="Up", target_branch="Release/1.2"
    )
    spec_override = SpecContract(
        id="FEAT-004",
        kind=SpecKind.FEAT,
        slug="ov",
        title="Ov",
        target_branch="release/1.2",
        verify_cmd="spec-verify",
        fast_verify_cmd="spec-fast",
    )

    # First match wins & case-sensitive fnmatchcase
    assert match_verify_profile(cfg, "release/1.2") == cfg.verify_profiles[0]
    assert match_verify_profile(cfg, "release/2.0") == cfg.verify_profiles[1]
    assert match_verify_profile(cfg, "Release/1.2") is None

    # Full verify_cmd precedence: CLI > spec > profile stage > profile default > proj stage/default
    assert resolve_verify_cmd(cfg, spec_override, stage="dispatch", cli_cmd="cli-cmd") == "cli-cmd"
    assert resolve_verify_cmd(cfg, spec_override, stage="dispatch") == "spec-verify"
    assert resolve_verify_cmd(cfg, spec_rel1, stage="dispatch") == "rel1-dispatch"
    assert resolve_verify_cmd(cfg, spec_rel1, stage="converge") == "rel1-converge"
    assert resolve_verify_cmd(cfg, spec_rel2, stage="dispatch") == "rel-broad-default"
    assert resolve_verify_cmd(cfg, spec_rel2, stage="converge") == "rel-broad-default"
    assert resolve_verify_cmd(cfg, spec_upper, stage="dispatch") == "proj-dispatch"
    assert resolve_verify_cmd(cfg, spec_upper, stage="converge") == "proj-converge"

    cfg_no_stage = cfg.model_copy(update={"dispatch_verify_cmd": None, "converge_verify_cmd": None})
    assert resolve_verify_cmd(cfg_no_stage, spec_upper, stage="dispatch") == "proj-default"

    # fast_verify_cmd precedence: spec > profile > project
    assert resolve_fast_verify_cmd(cfg, spec_override) == "spec-fast"
    assert resolve_fast_verify_cmd(cfg, spec_rel1) == "rel1-fast"
    assert resolve_fast_verify_cmd(cfg, spec_rel2) == "proj-fast"
    assert resolve_fast_verify_cmd(cfg, spec_upper) == "proj-fast"

    # timeout_sec precedence
    assert resolve_verify_timeout_sec(cfg, spec_rel1) == 900
    assert resolve_verify_timeout_sec(cfg, spec_rel2) == 600
    assert resolve_verify_timeout_sec(cfg, spec_upper) == 300

    # Per-call timeout_sec is clamped to verify_total_budget_sec (never extends total budget)
    observed_timeouts: list[float | None] = []

    def _fake_bounded(cmd: Any, **kwargs: Any) -> BoundedSubprocessResult:
        observed_timeouts.append(kwargs.get("timeout_sec"))
        return BoundedSubprocessResult(returncode=0, stdout="ok\n", stderr="", duration_ms=1)

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", _fake_bounded)
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_timeout_sec=300,
        verify_total_budget_sec=120,
    )
    clean_dir = temp_repo.parent / "clean-budget-check"
    clean_dir.mkdir(exist_ok=True)
    res = sb.run_verify(clean_dir, "true", timeout_sec=900)
    assert res.succeeded
    assert len(observed_timeouts) == 1
    assert observed_timeouts[0] is not None and observed_timeouts[0] <= 120.0

    # Without total budget, per-call timeout_sec is honored directly
    sb_uncapped = GitWorktreeSandbox(temp_repo, protected_paths=[], verify_timeout_sec=300)
    res_u = sb_uncapped.run_verify(clean_dir, "true", timeout_sec=45)
    assert res_u.succeeded
    assert observed_timeouts[-1] == 45.0


def test_cli_verify_and_workflow_verify_worktree_inject_context_and_profile(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "release/v2")
    probe = _env_dump_cmd(_CONTEXT_ENV_KEYS)
    cfg = load_config(temp_repo).model_copy(
        update={
            "default_verify_cmd": "echo default",
            "verify_profiles": [
                VerifyProfileRule(
                    name="rel-v2",
                    branches=["release/*"],
                    dispatch_verify_cmd=probe,
                    converge_verify_cmd=probe,
                    timeout_sec=180,
                )
            ],
        }
    )
    save_config(temp_repo, cfg)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="cli-ctx",
        title="Verify CLI and workflow context",
        target_branch="release/v2",
        allowed_paths=["app/"],
        verify_cmd="echo from-spec",
    )
    spec_store.mark_ready(spec.id)

    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, base_sha = sandbox.prepare_worktree(spec.id, f"fc/{spec.id}-{spec.slug}", "release/v2")
    try:
        (wt / "app" / "x.py").write_text("X = 1\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "fix: cli ctx")

        # 1. CLI `--cmd` wins over `spec.verify_cmd`; `--stage` picks stage; exec stage is `cli`
        cli_runner = CliRunner()
        res_cli = cli_runner.invoke(
            app,
            [
                "verify",
                spec.id,
                "--worktree",
                str(wt),
                "--stage",
                "converge",
                "--cmd",
                probe,
                "--path",
                str(temp_repo),
                "--json",
            ],
        )
        assert res_cli.exit_code == 0, res_cli.output
        payload = json.loads(res_cli.output)
        assert payload["ok"] is True
        assert payload["stage"] == "converge"
        cli_env = json.loads(payload["stdout"])
        assert cli_env["FORGECRUISE_TARGET_BRANCH"] == "release/v2"
        assert cli_env["FORGECRUISE_BASE_SHA"] == base_sha
        assert cli_env["FORGECRUISE_HEAD_SHA"] == head_sha
        assert cli_env["FORGECRUISE_SPEC_ID"] == spec.id
        assert cli_env["FORGECRUISE_SPEC_KIND"] == "fix"
        assert cli_env["FORGECRUISE_VERIFY_STAGE"] == "cli"
        assert cli_env["FORGECRUISE_VERIFY_PROFILE"] == "rel-v2"

        # 2. CLI without `--cmd` uses profile cmd when spec.verify_cmd is None
        spec_no_cmd = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="cli-prof",
            title="Profile fallback in CLI",
            target_branch="release/v2",
            allowed_paths=["app/"],
        )
        res_prof = cli_runner.invoke(
            app,
            [
                "verify",
                spec_no_cmd.id,
                "--worktree",
                str(wt),
                "--stage",
                "dispatch",
                "--path",
                str(temp_repo),
                "--json",
            ],
        )
        assert res_prof.exit_code == 0, res_prof.output
        prof_env = json.loads(json.loads(res_prof.output)["stdout"])
        assert prof_env["FORGECRUISE_VERIFY_STAGE"] == "cli"
        assert prof_env["FORGECRUISE_VERIFY_PROFILE"] == "rel-v2"

        # 3. WorkflowEngine.verify_worktree injects stage & profile
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=runtime_store,
            sandbox=sandbox,
            runner=MockRunner(),
            host=LocalGitAdapter(temp_repo, runtime_store),
        )
        wf_res = engine.verify_worktree(spec_no_cmd, wt, stage="converge")
        assert wf_res.succeeded
        wf_env = json.loads(wf_res.stdout)
        assert wf_env["FORGECRUISE_VERIFY_STAGE"] == "converge"
        assert wf_env["FORGECRUISE_VERIFY_PROFILE"] == "rel-v2"
        assert wf_env["FORGECRUISE_HEAD_SHA"] == head_sha
        assert wf_env["FORGECRUISE_BASE_SHA"] == base_sha
    finally:
        sandbox.cleanup_worktree(wt)


@pytest.mark.parametrize("branch_pattern", ["main", "release/*"])
def test_full_run_uses_one_pass_for_equivalent_verify_commands(
    temp_repo: Path, runtime_store: RuntimeStore, branch_pattern: str
) -> None:
    cfg = load_config(temp_repo)
    cfg.protected_branches = []
    cfg.default_verify_cmd = "true"
    cfg.verify_profiles = [
        VerifyProfileRule(name="branch", branches=[branch_pattern], default_verify_cmd="true")
    ]
    specs = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    runner = MockRunner()
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=specs,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths),
        runner=runner,
        host=LocalGitAdapter(temp_repo, runtime_store),
    )
    spec = specs.create_spec(kind=SpecKind.FIX, slug="one-pass", allowed_paths=["app/"])
    specs.mark_ready(spec.id)
    run = engine.tick(spec_id=spec.id)[0]
    assert run.phase == RunPhase.MERGED, run.status_reason
    assert len(runner.review_calls) == 1
    assert sum(step.kind == StepKind.VERIFY for step in runtime_store.list_steps(run.id)) == 1


def test_manifest_reads_both_stages_and_pins_local_target(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _git(temp_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(temp_repo, "commit", "--allow-empty", "-m", "advance local target")
    cfg = load_config(temp_repo)
    cfg.default_verify_cmd = 'test -r "$FORGECRUISE_CHANGED_FILES_FILE"'
    specs = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=specs,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths),
        runner=MockRunner(),
        host=LocalGitAdapter(temp_repo, runtime_store),
    )
    assert engine.runtime.resolve_verify_target_sha("main") == _git(temp_repo, "rev-parse", "HEAD")
    spec = specs.create_spec(kind=SpecKind.FIX, slug="manifest-stage", allowed_paths=["app/"])
    specs.mark_ready(spec.id)
    run = engine.tick(spec_id=spec.id)[0]
    assert sum(step.kind == StepKind.VERIFY for step in runtime_store.list_steps(run.id)) == 2, (
        run.status_reason
    )


def test_engine_fast_full_promotion_and_merge_trial_thread_verify_context(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "weekly/int")
    captured: list[dict[str, Any]] = []
    probe = _env_dump_cmd(_CONTEXT_ENV_KEYS)

    class _CapturingSandbox(GitWorktreeSandbox):
        def run_verify(
            self,
            worktree_path: Path,
            verify_cmd: str,
            *,
            stop_event: threading.Event | None = None,
            cache_dir: Path | None = None,
            verify_context: VerifyContext | None = None,
            timeout_sec: int | None = None,
        ) -> CommandExecutionResult:
            res = super().run_verify(
                worktree_path,
                verify_cmd,
                stop_event=stop_event,
                cache_dir=cache_dir,
                verify_context=verify_context,
                timeout_sec=timeout_sec,
            )
            if res.succeeded and res.stdout.strip().startswith("{"):
                captured.append(
                    {
                        "cmd": verify_cmd,
                        "timeout_sec": timeout_sec,
                        "env": json.loads(res.stdout),
                    }
                )
            return res

    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "verify_profiles": [
                VerifyProfileRule(
                    name="weekly-prof",
                    branches=["weekly/*"],
                    default_verify_cmd=probe,
                    fast_verify_cmd=probe,
                    timeout_sec=210,
                ),
                VerifyProfileRule(
                    name="main-promo",
                    branches=["main"],
                    converge_verify_cmd=probe,
                    timeout_sec=420,
                ),
            ],
        }
    )
    save_config(temp_repo, cfg)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = _CapturingSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)
    runner = MockRunner({"FIX-001": MockScenario(initial_files={"app/member.py": "MEMBER = 1\n"})})
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    # 1. Ordinary spec on weekly/int: fast + full verify in dispatch & converge
    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="ctx-member",
        title="Member spec",
        target_branch="weekly/int",
        allowed_paths=["app/member.py"],
    )
    spec_store.mark_ready(s1.id)
    runs1 = engine.tick(spec_id=s1.id)
    assert runs1[0].phase == RunPhase.MERGED
    stages_seen = [item["env"]["FORGECRUISE_VERIFY_STAGE"] for item in captured]
    assert "dispatch" in stages_seen and "converge" in stages_seen
    assert all(item["env"]["FORGECRUISE_VERIFY_PROFILE"] == "weekly-prof" for item in captured)
    assert all(item["env"]["FORGECRUISE_SPEC_ID"] == s1.id for item in captured)
    assert all(item["env"]["FORGECRUISE_SPEC_KIND"] == "fix" for item in captured)
    assert all(item["timeout_sec"] == 210 for item in captured)

    # 2. Promotion with base_sync_strategy=NONE -> execution stage is `promotion`
    captured.clear()
    p_none = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-none",
        title="Promotion direct stage",
        target_branch="main",
        promote_from="weekly/int",
        spec_review=False,
        integration_review=False,
        base_sync_strategy=BaseSyncStrategy.NONE,
    )
    spec_store.mark_ready(p_none.id)
    runs_p = engine.tick(spec_id=p_none.id)
    assert runs_p[0].phase == RunPhase.MERGED
    assert len(captured) == 1
    assert captured[0]["env"]["FORGECRUISE_VERIFY_STAGE"] == "promotion"
    assert captured[0]["env"]["FORGECRUISE_VERIFY_PROFILE"] == "main-promo"
    assert captured[0]["env"]["FORGECRUISE_SPEC_ID"] == p_none.id
    assert captured[0]["timeout_sec"] == 420

    # 3. Direct run_trial_merge_verify -> execution stage is `merge_trial`
    captured.clear()
    _create_branch(temp_repo, "feat/mt-direct")
    s_mt = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="mt-direct",
        title="Direct merge trial verify",
        target_branch="feat/mt-direct",
        allowed_paths=["app/"],
    )
    wt_mt, _ = sandbox.prepare_worktree(s_mt.id, f"fc/{s_mt.id}-mt", "feat/mt-direct")
    try:
        (wt_mt / "app" / "mt.py").write_text("MT = 1\n", encoding="utf-8")
        mt_head = sandbox.commit_all(wt_mt, "fix: mt")
        target_sha = _commit_file(
            temp_repo, "feat/mt-direct", "app/target_adv.py", "ADV = 1\n", "feat: advance"
        )
        run_mt = runtime_store.create_run(
            RunRecord(
                id=runtime_store.next_run_id(),
                spec_id=s_mt.id,
                phase=RunPhase.VERIFYING,
                stage=RunStage.CONVERGE,
                branch_name=f"fc/{s_mt.id}-mt",
                target_branch="feat/mt-direct",
                head_sha=mt_head,
            )
        )
        _, ok, fail_log, _ = run_trial_merge_verify(
            engine.runtime,
            s_mt,
            run_mt,
            wt_mt,
            target_sha,
            mt_head,
            probe,
            0,
        )
        assert ok is True, fail_log
        assert len(captured) == 1
        assert captured[0]["env"]["FORGECRUISE_VERIFY_STAGE"] == "merge_trial"
        assert captured[0]["env"]["FORGECRUISE_BASE_SHA"] == target_sha
        assert captured[0]["env"]["FORGECRUISE_HEAD_SHA"] == mt_head
        assert captured[0]["env"]["FORGECRUISE_TARGET_BRANCH"] == "feat/mt-direct"
        assert captured[0]["env"]["FORGECRUISE_VERIFY_PROFILE"] is None
    finally:
        sandbox.cleanup_worktree(wt_mt)


# ---------------------------------------------------------------------------
# 3. Honest verification digest & cross-stage / handoff reuse guards
# ---------------------------------------------------------------------------


def test_resolve_verify_profile_digest_sensitivity_and_reuse_guards(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec_store = FilesystemSpecStore(
        specs_root_path(temp_repo, load_config(temp_repo)), repo_root=temp_repo
    )
    spec = SpecContract(
        id="FIX-050",
        kind=SpecKind.FIX,
        slug="digest-check",
        title="Digest check",
        target_branch="main",
    )

    def _profile(cfg: ProjectConfig, *, stage: str, target_spec: SpecContract = spec) -> str:
        eng = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=runtime_store,
            sandbox=GitWorktreeSandbox(temp_repo, protected_paths=[]),
            runner=MockRunner(),
            host=LocalGitAdapter(temp_repo, runtime_store),
        )
        return eng.runtime.resolve_verify_profile(target_spec, stage=stage)

    # Legacy equivalent (no verify_profiles, no FORGECRUISE_VERIFY_STAGE): dispatch == converge
    base_cfg = ProjectConfig(default_verify_cmd="pytest -q")
    assert _profile(base_cfg, stage="dispatch") == _profile(base_cfg, stage="converge")

    for field in ("default_verify_cmd", "fast_verify_cmd"):
        cfg = base_cfg.model_copy(update={field: 'cat "$FORGECRUISE_CHANGED_FILES_FILE"'})
        assert _profile(cfg, stage="dispatch") != _profile(cfg, stage="converge")

    # Every observable input changes the digest
    assert _profile(base_cfg, stage="converge") != _profile(
        base_cfg.model_copy(update={"default_verify_cmd": "pytest -k unit"}), stage="converge"
    )
    assert _profile(base_cfg, stage="converge") != _profile(
        base_cfg.model_copy(update={"fast_verify_cmd": "ruff check ."}), stage="converge"
    )
    assert _profile(base_cfg, stage="converge") != _profile(
        base_cfg.model_copy(update={"verify_timeout_sec": 600}), stage="converge"
    )
    assert _profile(base_cfg, stage="converge") != _profile(
        base_cfg.model_copy(update={"verify_env_passthrough": ["ROS_DISTRO"]}), stage="converge"
    )
    assert _profile(base_cfg, stage="converge") != _profile(
        base_cfg,
        stage="converge",
        target_spec=spec.model_copy(update={"target_branch": "release/v1"}),
    )

    pt_cfg = base_cfg.model_copy(update={"verify_env_passthrough": ["ROS_DISTRO"]})
    monkeypatch.delenv("ROS_DISTRO", raising=False)
    absent = _profile(pt_cfg, stage="converge")
    monkeypatch.setenv("ROS_DISTRO", "")
    assert absent == _profile(pt_cfg, stage="converge")
    monkeypatch.setenv("ROS_DISTRO", "noetic")
    original = _profile(pt_cfg, stage="converge")
    assert original != absent and "noetic" not in original
    monkeypatch.setenv("ROS_DISTRO", "humble")
    assert _profile(pt_cfg, stage="converge") != original
    monkeypatch.setenv("ROS_DISTRO", "noetic")
    assert _profile(pt_cfg, stage="dispatch") == original

    # Referencing FORGECRUISE_VERIFY_STAGE makes dispatch != converge even with identical command
    stage_ref_cfg = ProjectConfig(default_verify_cmd='sh -c "echo $FORGECRUISE_VERIFY_STAGE"')
    assert _profile(stage_ref_cfg, stage="dispatch") != _profile(stage_ref_cfg, stage="converge")

    fast_stage_ref_cfg = ProjectConfig(
        default_verify_cmd="pytest -q",
        fast_verify_cmd='sh -c "echo $FORGECRUISE_VERIFY_STAGE"',
    )
    assert _profile(fast_stage_ref_cfg, stage="dispatch") != _profile(
        fast_stage_ref_cfg, stage="converge"
    )

    # Non-empty verify_profiles makes dispatch != converge even when same command resolves
    prof_cfg = ProjectConfig(
        default_verify_cmd="pytest -q",
        verify_profiles=[
            VerifyProfileRule(name="p1", branches=["main"], default_verify_cmd="pytest -q")
        ],
    )
    assert _profile(prof_cfg, stage="dispatch") != _profile(prof_cfg, stage="converge")
    # Changing profile name changes digest
    prof_cfg_renamed = ProjectConfig(
        default_verify_cmd="pytest -q",
        verify_profiles=[
            VerifyProfileRule(name="p2", branches=["main"], default_verify_cmd="pytest -q")
        ],
    )
    assert _profile(prof_cfg, stage="converge") != _profile(prof_cfg_renamed, stage="converge")


def test_converge_stage_rejects_stale_handoff_and_missing_or_changed_evidence(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/reuse-guard")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "default_verify_cmd": "true",
        }
    )
    save_config(temp_repo, cfg)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="reuse-guard",
        title="Converge reuse guard",
        target_branch="feat/reuse-guard",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    review_count = 0

    class _CountingReviewRunner(MockRunner):
        def run_review(self, request: Any) -> Any:
            nonlocal review_count
            review_count += 1
            return super().run_review(request)

    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)
    runner = _CountingReviewRunner()
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        review_runner=runner,
        host=host,
    )

    branch = f"fc/{spec.id}-{spec.slug}"
    wt, _ = sandbox.prepare_worktree(spec.id, branch, "feat/reuse-guard")
    (wt / "app" / "rg.py").write_text("RG = 1\n", encoding="utf-8")
    head_sha = sandbox.commit_all(wt, "fix: rg")
    sandbox.cleanup_worktree(wt)
    pr = host.ensure_pull_request(
        spec=spec, branch_name=branch, target_branch="feat/reuse-guard", head_sha=head_sha, body=""
    )

    # Seed a prior run with a stale/missing verified_runs entry
    prior = runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=spec.id,
            phase=RunPhase.ABORTED,
            stage=RunStage.DISPATCH,
            branch_name=branch,
            target_branch="feat/reuse-guard",
            pr_number=pr.number,
            pr_url=pr.url,
            head_sha=head_sha,
        )
    )

    # 1. Missing verified_runs evidence -> must NOT skip local checks
    review_count = 0
    stale_handoff = HandoffEnvelope(
        project_id="demo-app",
        spec_id=spec.id,
        spec_sha=compute_spec_sha(spec),
        executor_host="host-a",
        branch_name=branch,
        head_sha=head_sha,
        stage=HandoffStage.HANDOFF,
        state=HandoffState.READY_FOR_CONVERGE,
        verify_profile="sha256:stale-digest",
    )
    res_stale = engine.converge_spec(
        spec,
        handoff=stale_handoff,
        pr=pr,
        resume_verified_head_sha=head_sha,
    )
    assert res_stale.phase == RunPhase.MERGED
    assert review_count == 1  # ran fresh review/verify instead of trusting stale handoff!
    assert prior.id != res_stale.id


# ---------------------------------------------------------------------------
# 4. Machine-local verify_env_passthrough isolation and fail-closed validation
# ---------------------------------------------------------------------------


def test_verify_env_passthrough_local_only_and_strictly_isolated_to_verify_cmd(
    tmp_path: Path, temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Tracked single-repo config.yaml rejects verify_env_passthrough
    single_repo = tmp_path / "single"
    single_repo.mkdir()
    single_cfg = single_repo / ".forgecruise" / "config.yaml"
    single_cfg.parent.mkdir(parents=True, exist_ok=True)
    single_cfg.write_text(
        yaml.safe_dump({"project_name": "single", "verify_env_passthrough": ["ROS_DISTRO"]}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="verify_env_passthrough"):
        load_config(single_repo, env={})

    # 2. Tracked workspace.yaml (flat and defaults) & project config.yaml reject it
    with pytest.raises(ConfigError, match="verify_env_passthrough"):
        WorkspaceConfig.model_validate({"verify_env_passthrough": ["ROS_DISTRO"]})
    with pytest.raises(ConfigError, match="verify_env_passthrough"):
        WorkspaceConfig.model_validate({"defaults": {"verify_env_passthrough": ["ROS_DISTRO"]}})

    ws_root = tmp_path / "ws-pt"
    ws_cfg = WorkspaceConfig()
    save_workspace_config(ws_root, ws_cfg)
    proj_dir = project_dir_path(ws_root, ws_cfg, "robot")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "robot",
                "repo_path": str(temp_repo),
                "verify_env_passthrough": ["ROS_DISTRO"],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="verify_env_passthrough"):
        load_workspace_project_context(ws_root, "robot", env={})

    # 3. Allowed in local.yaml (global & per-project override), list replaces as a unit
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "robot",
                "repo_path": str(temp_repo),
                "prepend_worktree_pythonpath": True,
                "verify_env_allowlist": ["NO_PROXY"],
            }
        ),
        encoding="utf-8",
    )
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "verify_env_passthrough": ["GLOBAL_BUILD_TAG"],
                "projects": {
                    "robot": {
                        "verify_env_passthrough": ["ROS_DISTRO", "CMAKE_BUILD_TYPE", "UNSET_VAR"],
                        "verify_cache_dir": str(tmp_path / "npm-cache"),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    ctx = load_workspace_project_context(ws_root, "robot", env={})
    assert ctx.config.verify_env_passthrough == ["ROS_DISTRO", "CMAKE_BUILD_TYPE", "UNSET_VAR"]

    # 4. Runtime execution: passthrough reaches verify_cmd ONLY (surviving cache + PYTHONPATH),
    #    never setup_cmd, build_sanitized_env (Coding/Review agents), or OrcaCLIClient.
    monkeypatch.setenv("ROS_DISTRO", "noetic")
    monkeypatch.setenv("CMAKE_BUILD_TYPE", "Release")
    monkeypatch.setenv("GLOBAL_BUILD_TAG", "should-not-leak")
    monkeypatch.setenv("EMPTY_BUILD_VAR", "")
    monkeypatch.delenv("UNSET_VAR", raising=False)
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")

    sandbox = build_sandbox(ctx)
    assert isinstance(sandbox, GitWorktreeSandbox)
    probe_keys = [
        "ROS_DISTRO",
        "CMAKE_BUILD_TYPE",
        "GLOBAL_BUILD_TAG",
        "UNSET_VAR",
        "NO_PROXY",
        "npm_config_cache",
        "XDG_CACHE_HOME",
        "PYTHONPATH",
        "GIT_CONFIG_GLOBAL",
    ]
    task_cache = tmp_path / "task-cache"
    wt_pt, _ = sandbox.prepare_worktree("FIX-900", "fc/FIX-900-pt", "main")
    try:
        res = sandbox.run_verify_with_cache(wt_pt, _env_dump_cmd(probe_keys), cache_dir=task_cache)
        assert res.succeeded, res.stderr
        v_env = json.loads(res.stdout)
        assert v_env["ROS_DISTRO"] == "noetic"
        assert v_env["CMAKE_BUILD_TYPE"] == "Release"
        assert v_env["GLOBAL_BUILD_TAG"] is None
        assert v_env["UNSET_VAR"] is None
        assert v_env["NO_PROXY"] == "localhost,127.0.0.1"
        assert v_env["npm_config_cache"] == str(tmp_path / "npm-cache")
        assert v_env["XDG_CACHE_HOME"] == str((task_cache / "xdg").resolve())
        assert v_env["PYTHONPATH"] is not None
        assert v_env["GIT_CONFIG_GLOBAL"] == "/dev/null"

        # Empty runtime value is skipped
        sb_empty = GitWorktreeSandbox(
            temp_repo, protected_paths=[], verify_env_passthrough=["EMPTY_BUILD_VAR"]
        )
        res_empty = sb_empty.run_verify(wt_pt, _env_dump_cmd(["EMPTY_BUILD_VAR"]))
        assert res_empty.succeeded
        assert json.loads(res_empty.stdout)["EMPTY_BUILD_VAR"] is None

        # Control characters in runtime value fail closed without leaking the value
        monkeypatch.setenv("ROS_DISTRO", "noetic\nsecret_injected_line")
        with pytest.raises(WorkspaceError) as ctrl_exc:
            sandbox.run_verify(wt_pt, "true")
        assert "ROS_DISTRO" in str(ctrl_exc.value)
        assert "secret_injected_line" not in str(ctrl_exc.value)
        monkeypatch.setenv("ROS_DISTRO", "noetic")
    finally:
        sandbox.cleanup_worktree(wt_pt)

    # Isolated from build_sanitized_env (Coding/Review runners) & OrcaCLIClient
    agent_env = build_sanitized_env()
    assert "ROS_DISTRO" not in agent_env
    assert "CMAKE_BUILD_TYPE" not in agent_env
    orca_env = OrcaCLIClient(cli_bin="orca-ide")._build_env()
    assert "ROS_DISTRO" not in orca_env

    # Isolated from setup_cmd in RepoManager
    setup_out = tmp_path / "setup-env.json"
    setup_ctx = ctx.model_copy(
        update={
            "config": ctx.config.model_copy(
                update={
                    "setup_cmd": (
                        f"python3 -c 'import json, os; "
                        f'open({json.dumps(str(setup_out))}, "w").write(json.dumps('
                        f'{{"ROS_DISTRO": os.environ.get("ROS_DISTRO")}}))\''
                    )
                }
            )
        }
    )
    RepoManager().ensure_ready(setup_ctx, fetch=False, run_setup=True)
    assert json.loads(setup_out.read_text(encoding="utf-8")) == {"ROS_DISTRO": None}


@pytest.mark.parametrize(
    "forbidden_key",
    [
        # Engine-owned & isolated (including case variants)
        "HOME",
        "home",
        "PATH",
        "USER",
        "LOGNAME",
        "TEMP",
        "TMP",
        "TMPDIR",
        "TERM",
        "LANG",
        "LC_ALL",
        "lc_ctype",
        "SYSTEMROOT",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "XDG_CACHE_HOME",
        "PIP_CACHE_DIR",
        "GOCACHE",
        "GOMODCACHE",
        "CARGO_HOME",
        "FORGECRUISE_SPEC_ID",
        "forgecruise_target_branch",
        # Proxy/cache allowlist keys (including case variants)
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "NO_PROXY",
        "npm_config_cache",
        "NPM_CONFIG_CACHE",
        "npm_config_prefer_offline",
        # Secret/auth/provider patterns & SENSITIVE_ENV_KEYS
        "GH_TOKEN",
        "gh_token",
        "GITHUB_TOKEN",
        "GITHUB_ACTIONS",
        "GITLAB_TOKEN",
        "BITBUCKET_WORKSPACE",
        "AWS_ACCESS_KEY_ID",
        "AWS_REGION",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "CUSTOM_TOKEN",
        "SIGNING_KEY",
        "APP_SECRET",
        "DB_PASSWORD",
        "USER_PASSWD",
        "MY_CREDENTIAL_FILE",
        "SVC_AUTH_HEADER",
        # Execution/loader/shell/git/ssh injection controls
        "GIT_DIR",
        "GIT_CONFIG_GLOBAL",
        "git_ssh_command",
        "LD_PRELOAD",
        "ld_library_path",
        "DYLD_INSERT_LIBRARIES",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "NODE_OPTIONS",
        "NODE_PATH",
        "BASH_ENV",
        "ENV",
        "IFS",
        "PROMPT_COMMAND",
        "SHELLOPTS",
        "SSH_AUTH_SOCK",
        # Invalid key syntax
        "lowercase_var",
        "1STARTS_WITH_DIGIT",
        "A" * 65,
        "BAD-DASH",
    ],
)
def test_verify_env_passthrough_rejects_all_forbidden_and_invalid_keys_load_and_runtime(
    tmp_path: Path, temp_repo: Path, forbidden_key: str
) -> None:
    with pytest.raises(ConfigError):
        LocalOverridesConfig.model_validate({"verify_env_passthrough": [forbidden_key]})
    with pytest.raises(ConfigError):
        ProjectConfig(verify_env_passthrough=[forbidden_key])
    with pytest.raises(WorkspaceError):
        GitWorktreeSandbox(temp_repo, protected_paths=[], verify_env_passthrough=[forbidden_key])

    # Runtime assembly also fails closed even if attribute is mutated after construction
    clean_dir = tmp_path / "clean-run"
    clean_dir.mkdir()
    sb = GitWorktreeSandbox(temp_repo, protected_paths=[])
    sb.verify_env_passthrough = (forbidden_key,)
    with pytest.raises(WorkspaceError):
        sb.run_verify(clean_dir, "true")


def test_workspace_default_credentials_remain_forbidden_after_project_clear(
    tmp_path: Path, temp_repo: Path
) -> None:
    ws = tmp_path / "ws"
    key = "CORP_SVC_CRED"
    cfg = WorkspaceConfig(
        defaults=ProjectConfig(host_auth=HostAuthConfig(provider="gitlab", token_env=key))
    )
    save_workspace_config(ws, cfg)
    project = project_dir_path(ws, cfg, "beta")
    project.mkdir(parents=True)
    project_config_path(project).write_text(
        yaml.safe_dump({"repo_path": str(temp_repo), "host_auth": None}), encoding="utf-8"
    )
    ctx = load_workspace_project_context(ws, "beta", env={})
    assert ctx.config.host_auth is None
    assert key in build_sandbox(ctx).verify_env_forbidden_keys
    local_overrides_path(ws).write_text(
        yaml.safe_dump({"verify_env_passthrough": [key]}), encoding="utf-8"
    )
    with pytest.raises(ConfigError, match=key):
        load_workspace_project_context(ws, "beta", env={})


def test_workspace_credentials_forbidden_across_sibling_projects(
    temp_repo: Path, tmp_path: Path
) -> None:
    from forgecruise.workspace_daemon import WorkspaceDaemon

    ws = tmp_path / "ws"
    cfg = WorkspaceConfig()
    save_workspace_config(ws, cfg)
    for pid in ("alpha", "beta"):
        project = project_dir_path(ws, cfg, pid)
        project.mkdir(parents=True)
        raw: dict[str, Any] = {"repo_path": str(temp_repo)}
        if pid == "alpha":
            raw["host_auth"] = {"provider": "gitlab", "human_token_env": "CORP_HUMAN"}
        project_config_path(project).write_text(yaml.safe_dump(raw), encoding="utf-8")

    alpha = {
        "host_auth": {"token_env": "CORP_GIT_PAT"},
        "webhook_trigger": {"secret_env": "CORP_HMAC"},
        "notifications": {
            "sinks": [
                {"type": "webhook", "url": "https://example.com/hook", "secret_env": "CORP_SIGN"}
            ]
        },
    }
    local_keys = {"CORP_GIT_PAT", "CORP_HMAC", "CORP_SIGN"}
    for key in local_keys:
        passthrough = {"verify_env_passthrough": [key]}
        for config in (
            {**alpha, **passthrough},
            {"projects": {"alpha": alpha, "beta": passthrough}},
            {"projects": {"alpha": alpha}, **passthrough},
        ):
            with pytest.raises(ConfigError, match=key):
                LocalOverridesConfig.model_validate(config)

    local_overrides_path(ws).write_text(
        yaml.safe_dump({"projects": {"alpha": alpha}}), encoding="utf-8"
    )
    ctx = load_workspace_project_context(ws, "beta", env={})
    assert local_keys.issubset(ctx.workspace_secret_env_keys)
    contexts, errors = WorkspaceDaemon(ws, env={})._discover_project_contexts()
    assert not errors
    beta = next(c for c in contexts if c.project_id == "beta")
    for kind in (SandboxKind.GIT, SandboxKind.ORCA):
        beta.config.sandbox = kind
        sb = build_sandbox(beta)
        assert isinstance(sb, GitWorktreeSandbox)
        assert (local_keys | {"CORP_HUMAN"}).issubset(sb.verify_env_forbidden_keys)
        clean_dir = tmp_path / kind.value
        clean_dir.mkdir()
        sb.verify_env_passthrough = ("CORP_HMAC",)
        with pytest.raises(WorkspaceError, match="CORP_HMAC"):
            sb.run_verify(clean_dir, "true")


def test_verify_env_passthrough_rejects_configured_host_auth_credential_env_names(
    temp_repo: Path, tmp_path: Path
) -> None:
    # Non-pattern custom credential names configured in host_auth must still be rejected!
    host_auth = HostAuthConfig(
        provider="gitlab",
        token_env="CORP_BOT_HANDLE",
        human_token_env="CORP_HUMAN_HANDLE",
    )
    for bad in ("CORP_BOT_HANDLE", "CORP_HUMAN_HANDLE", "corp_bot_handle"):
        with pytest.raises(ConfigError):
            ProjectConfig(host_auth=host_auth, verify_env_passthrough=[bad])
        with pytest.raises(ConfigError):
            LocalOverridesConfig.model_validate(
                {
                    "host_auth": host_auth.model_dump(mode="python"),
                    "verify_env_passthrough": [bad],
                }
            )
        with pytest.raises(WorkspaceError):
            GitWorktreeSandbox(
                temp_repo,
                protected_paths=[],
                verify_env_passthrough=[bad],
                verify_env_forbidden_keys=["CORP_BOT_HANDLE", "CORP_HUMAN_HANDLE"],
            )
        with pytest.raises(WorkspaceError):
            OrcaWorktreeSandbox(
                temp_repo,
                protected_paths=[],
                verify_env_passthrough=[bad],
                verify_env_forbidden_keys=["CORP_BOT_HANDLE", "CORP_HUMAN_HANDLE"],
            )

    # Factory wires configured credential env names into both Git and Orca sandboxes
    cfg = ProjectConfig(
        project_name="cred-guard",
        host_auth=host_auth,
        verify_env_passthrough=["ROS_DISTRO"],
    )
    for kind in (SandboxKind.GIT, SandboxKind.ORCA):
        ctx = WorkspaceContext(
            mode=WorkspaceMode.SINGLE_REPO,
            workspace_root=temp_repo,
            control_root=temp_repo,
            config=cfg.model_copy(update={"sandbox": kind}),
            specs_root=temp_repo / "specs",
            lessons_dir=temp_repo / "specs" / "lessons",
            state_dir=tmp_path / f"s-{kind.value}",
            runtime_db=tmp_path / f"s-{kind.value}" / "runtime.db",
            worktrees_dir=tmp_path / f"s-{kind.value}" / "worktrees",
            target_repo=temp_repo,
        )
        sb = build_sandbox(ctx)
        assert isinstance(sb, GitWorktreeSandbox)
        assert sb.verify_env_passthrough == ("ROS_DISTRO",)
        assert sb.verify_env_forbidden_keys == ("CORP_BOT_HANDLE", "CORP_HUMAN_HANDLE")
        # Mutating passthrough to a configured credential fails closed at runtime
        clean_dir = tmp_path / f"clean-{kind.value}"
        clean_dir.mkdir()
        sb.verify_env_passthrough = ("CORP_BOT_HANDLE",)
        with pytest.raises(WorkspaceError, match="CORP_BOT_HANDLE"):
            sb.run_verify(clean_dir, "true")


def test_workspace_sandbox_protocol_accepts_verify_context_and_timeout(
    temp_repo: Path, tmp_path: Path
) -> None:
    """Callers typed against `WorkspaceSandbox` can invoke `run_verify` with context & timeout."""
    from forgecruise.ports import WorkspaceSandbox

    cfg = ProjectConfig(project_name="proto-check", protected_paths=[])
    ctx = WorkspaceContext(
        mode=WorkspaceMode.SINGLE_REPO,
        workspace_root=temp_repo,
        control_root=temp_repo,
        config=cfg,
        specs_root=temp_repo / "specs",
        lessons_dir=temp_repo / "specs" / "lessons",
        state_dir=tmp_path / "state",
        runtime_db=tmp_path / "state" / "runtime.db",
        worktrees_dir=tmp_path / "state" / "worktrees",
        target_repo=temp_repo,
    )
    sandbox: WorkspaceSandbox = build_sandbox(ctx)
    assert isinstance(sandbox, WorkspaceSandbox)

    wt, _ = sandbox.prepare_worktree("FEAT-063", "fc/FEAT-063-proto", "main")
    try:
        vctx = VerifyContext(
            target_branch="main",
            spec_id="FEAT-063",
            spec_kind="feat",
            verify_stage="dispatch",
            verify_profile="proto",
        )
        res = sandbox.run_verify(
            wt,
            _env_dump_cmd(
                [
                    "FORGECRUISE_TARGET_BRANCH",
                    "FORGECRUISE_SPEC_ID",
                    "FORGECRUISE_VERIFY_STAGE",
                    "FORGECRUISE_VERIFY_PROFILE",
                ]
            ),
            verify_context=vctx,
            timeout_sec=60,
        )
        assert res.succeeded, res.stderr
        env_map = json.loads(res.stdout)
        assert env_map["FORGECRUISE_TARGET_BRANCH"] == "main"
        assert env_map["FORGECRUISE_SPEC_ID"] == "FEAT-063"
        assert env_map["FORGECRUISE_VERIFY_STAGE"] == "dispatch"
        assert env_map["FORGECRUISE_VERIFY_PROFILE"] == "proto"
    finally:
        sandbox.cleanup_worktree(wt)


# ---------------------------------------------------------------------------
# 4. FEAT-076: Host-computed verification diff manifest v1
# ---------------------------------------------------------------------------


def _manifest_dump_cmd() -> str:
    return (
        "python3 -c 'import json, os, pathlib; "
        'p = os.environ.get("FORGECRUISE_CHANGED_FILES_FILE"); '
        'data = json.loads(pathlib.Path(p).read_text(encoding="utf-8")) if p else None; '
        'print(json.dumps({"path": p, "manifest": data}, sort_keys=True))\''
    )


def test_changed_files_manifest_direct_trial_merge_and_ancestor_fast_path(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Verify v1 manifest across direct verify, diverged trial-merge, and ancestor fast-path."""
    _create_branch(temp_repo, "feat/manifest-target")
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=[])
    wt, base_sha = sandbox.prepare_worktree(
        "FEAT-076", "fc/FEAT-076-manifest", "feat/manifest-target"
    )
    try:
        # Candidate adds a regular file + dotfile, modifies existing file, deletes README
        (wt / "app" / "cand.py").write_text("CAND = 1\n", encoding="utf-8")
        (wt / ".hidden").mkdir(exist_ok=True)
        (wt / ".hidden" / "cfg.yml").write_text("k: v\n", encoding="utf-8")
        (wt / "app" / "service.py").write_text("UPDATED = True\n", encoding="utf-8")
        readme_path = wt / "README.md"
        if readme_path.exists():
            readme_path.unlink()
            expected_deleted = [{"path": "README.md", "change_kind": "deleted"}]
        else:
            expected_deleted = []
        cand_head = sandbox.commit_all(wt, "feat: candidate changes")
        cand_tree = _git(temp_repo, "rev-parse", f"{cand_head}^{{tree}}")

        expected_source = sorted(
            [
                {"path": ".hidden/cfg.yml", "change_kind": "added"},
                {"path": "app/cand.py", "change_kind": "added"},
                {"path": "app/service.py", "change_kind": "modified"},
                *expected_deleted,
            ],
            key=lambda item: item["path"],
        )

        # 1. Direct verify with zero target drift
        res_nodrift = sandbox.run_verify(
            wt,
            _manifest_dump_cmd(),
            verify_context=VerifyContext(
                target_branch="feat/manifest-target",
                base_sha=base_sha,
                target_sha=base_sha,
                head_sha=cand_head,
                spec_id="FEAT-076",
                spec_kind="feat",
                verify_stage="dispatch",
                verify_profile="prof-a",
            ),
        )
        assert res_nodrift.succeeded, res_nodrift.stderr
        out_nd = json.loads(res_nodrift.stdout)
        manifest_path_nd = Path(out_nd["path"])
        assert not manifest_path_nd.exists(), "Host manifest must be deleted in finally:"
        assert not manifest_path_nd.parent.exists()
        assert not manifest_path_nd.is_relative_to(wt.resolve())
        m_nd = out_nd["manifest"]
        assert m_nd == {
            "schema_version": 1,
            "complete": True,
            "verify_stage": "dispatch",
            "verify_profile": "prof-a",
            "target_branch": "feat/manifest-target",
            "merge_base_sha": base_sha,
            "target_sha": base_sha,
            "head_sha": cand_head,
            "tested_tree_oid": cand_tree,
            "source_changes": expected_source,
            "target_drift": [],
            "tested_tree_diff": expected_source,
        }

        # 2. Ancestor fast-path on run_detached_trial_merge_verify:
        #    (a) clean worktree at clean_head
        res_anc_clean = sandbox.run_detached_trial_merge_verify(
            cand_head,
            base_sha,
            "feat/manifest-target",
            _manifest_dump_cmd(),
            worktree_path=wt,
        )
        assert res_anc_clean.succeeded, res_anc_clean.stderr
        m_anc = json.loads(res_anc_clean.stdout)["manifest"]
        assert m_anc["complete"] is True
        assert m_anc["verify_stage"] == "merge_trial"
        assert m_anc["merge_base_sha"] == base_sha
        assert m_anc["target_sha"] == base_sha
        assert m_anc["head_sha"] == cand_head
        assert m_anc["tested_tree_oid"] == cand_tree
        assert m_anc["target_drift"] == []
        assert m_anc["source_changes"] == expected_source
        assert m_anc["tested_tree_diff"] == expected_source

        #    (b) dirty worktree on ancestor fast-path MUST fall back to clean detached checkout
        (wt / "app" / "dirty_uncommitted.py").write_text("DIRTY = 1\n", encoding="utf-8")
        try:
            probe_clean_fast = (
                "python3 -c 'import json, os, pathlib; "
                'p = pathlib.Path(os.environ["FORGECRUISE_CHANGED_FILES_FILE"]); '
                "m = json.loads(p.read_text()); "
                'dirty = pathlib.Path("app/dirty_uncommitted.py").exists(); '
                'print(json.dumps({"dirty_present": dirty, "manifest": m}, sort_keys=True))\''
            )
            res_anc_dirty = sandbox.run_detached_trial_merge_verify(
                cand_head,
                base_sha,
                "feat/manifest-target",
                probe_clean_fast,
                worktree_path=wt,
            )
            assert res_anc_dirty.succeeded, res_anc_dirty.stderr
            anc_dirty_out = json.loads(res_anc_dirty.stdout)
            assert anc_dirty_out["dirty_present"] is False
            assert anc_dirty_out["manifest"]["complete"] is True
            assert anc_dirty_out["manifest"]["merge_base_sha"] == base_sha
            assert anc_dirty_out["manifest"]["target_drift"] == []
            assert anc_dirty_out["manifest"]["tested_tree_oid"] == cand_tree
        finally:
            (wt / "app" / "dirty_uncommitted.py").unlink()

        #    (c) worktree at different HEAD != clean_head on ancestor fast-path MUST use clean_head
        (wt / "app" / "extra_commit.py").write_text("EXTRA = 1\n", encoding="utf-8")
        extra_head = sandbox.commit_all(wt, "feat: extra commit not in clean_head")
        assert extra_head != cand_head
        res_anc_head_mismatch = sandbox.run_detached_trial_merge_verify(
            cand_head,
            base_sha,
            "feat/manifest-target",
            _manifest_dump_cmd(),
            worktree_path=wt,
        )
        assert res_anc_head_mismatch.succeeded, res_anc_head_mismatch.stderr
        m_mismatch = json.loads(res_anc_head_mismatch.stdout)["manifest"]
        assert m_mismatch["complete"] is True
        assert m_mismatch["head_sha"] == cand_head
        assert m_mismatch["tested_tree_oid"] == cand_tree
        assert m_mismatch["source_changes"] == expected_source
        assert m_mismatch["target_drift"] == []
        # Reset wt back to cand_head for remaining assertions
        _git(wt, "reset", "--hard", cand_head)

        # 3. Target branch drifts ahead -> direct verify vs trial-merge verify separation
        drifted_target_sha = _commit_file(
            temp_repo,
            "feat/manifest-target",
            "app/target_only.py",
            "TARGET_ONLY = 1\n",
            "feat: advance target branch",
        )

        # Direct verify on cand_head: source_changes excludes drift, target_drift captures it,
        # and tested_tree_diff compares drifted_target -> cand_head tree.
        res_direct_drift = sandbox.run_verify(
            wt,
            _manifest_dump_cmd(),
            verify_context=VerifyContext(
                target_branch="feat/manifest-target",
                base_sha=base_sha,
                target_sha=drifted_target_sha,
                head_sha=cand_head,
                verify_stage="converge",
            ),
        )
        assert res_direct_drift.succeeded, res_direct_drift.stderr
        m_dd = json.loads(res_direct_drift.stdout)["manifest"]
        assert m_dd["complete"] is True
        assert m_dd["merge_base_sha"] == base_sha
        assert m_dd["target_sha"] == drifted_target_sha
        assert m_dd["head_sha"] == cand_head
        assert m_dd["tested_tree_oid"] == cand_tree
        assert m_dd["source_changes"] == expected_source
        assert m_dd["target_drift"] == [{"path": "app/target_only.py", "change_kind": "added"}]
        assert m_dd["tested_tree_diff"] == sorted(
            [*expected_source, {"path": "app/target_only.py", "change_kind": "deleted"}],
            key=lambda item: item["path"],
        )

        # Trial-merge verify: tested_tree merges target + head, so tested_tree_diff == source
        res_tm = sandbox.run_verify_with_trial_merge(
            wt,
            "feat/manifest-target",
            _manifest_dump_cmd(),
            verify_context=VerifyContext(
                target_branch="feat/manifest-target",
                base_sha=base_sha,
                target_sha=drifted_target_sha,
                head_sha=cand_head,
                verify_profile="tm-prof",
            ),
        )
        assert res_tm.succeeded, res_tm.stderr
        m_tm = json.loads(res_tm.stdout)["manifest"]
        assert m_tm["complete"] is True
        assert m_tm["verify_stage"] == "merge_trial"
        assert m_tm["verify_profile"] == "tm-prof"
        assert m_tm["merge_base_sha"] == base_sha
        assert m_tm["target_sha"] == drifted_target_sha
        assert m_tm["head_sha"] == cand_head
        assert m_tm["tested_tree_oid"] != cand_tree
        assert m_tm["source_changes"] == expected_source
        assert m_tm["target_drift"] == [{"path": "app/target_only.py", "change_kind": "added"}]
        assert m_tm["tested_tree_diff"] == expected_source

        # Engine `verify_worktree` resolves target_sha directly (distinct from base_sha merge-base)
        cfg = load_config(temp_repo).model_copy(update={"default_verify_cmd": _manifest_dump_cmd()})
        spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="manifest-engine",
            title="Manifest engine target_sha check",
            target_branch="feat/manifest-target",
            allowed_paths=["app/"],
        )
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=runtime_store,
            sandbox=sandbox,
            runner=MockRunner(),
            host=LocalGitAdapter(temp_repo, runtime_store),
        )
        res_eng = engine.verify_worktree(spec, wt, stage="dispatch")
        assert res_eng.succeeded, res_eng.stderr
        m_eng = json.loads(res_eng.stdout)["manifest"]
        assert m_eng["complete"] is True
        assert m_eng["merge_base_sha"] == base_sha
        assert m_eng["target_sha"] == drifted_target_sha
        assert m_eng["target_drift"] == [{"path": "app/target_only.py", "change_kind": "added"}]
    finally:
        sandbox.cleanup_worktree(wt)


def test_changed_files_manifest_fail_closed_incomplete_states_and_cleanup(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify honest `complete: false` + `null` arrays across every unprovable state."""
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=[])
    wt, base_sha = sandbox.prepare_worktree("FEAT-076-FC", "fc/FEAT-076-fc", "main")
    try:
        (wt / "app" / "x.py").write_text("X = 1\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "fix: x")

        # 1. Non-Git directory -> complete=False, all diff arrays None, cleaned up in finally:
        non_git = tmp_path / "plain-non-git"
        non_git.mkdir()
        res_ng = sandbox.run_verify(non_git, _manifest_dump_cmd())
        assert res_ng.succeeded, res_ng.stderr
        out_ng = json.loads(res_ng.stdout)
        assert not Path(out_ng["path"]).exists()
        m_ng = out_ng["manifest"]
        assert m_ng["schema_version"] == 1
        assert m_ng["complete"] is False
        assert m_ng["merge_base_sha"] is None
        assert m_ng["tested_tree_oid"] is None
        assert m_ng["source_changes"] is None
        assert m_ng["target_drift"] is None
        assert m_ng["tested_tree_diff"] is None

        # 2. Missing target_sha (even when base_sha is set!) -> NEVER confuse base_sha for target
        res_no_target = sandbox.run_verify(
            wt,
            _manifest_dump_cmd(),
            verify_context=VerifyContext(base_sha=base_sha, head_sha=head_sha, verify_stage="cli"),
        )
        assert res_no_target.succeeded, res_no_target.stderr
        m_nt = json.loads(res_no_target.stdout)["manifest"]
        assert m_nt["complete"] is False
        assert m_nt["target_sha"] is None
        assert m_nt["merge_base_sha"] is None
        assert m_nt["source_changes"] is None
        assert m_nt["target_drift"] is None
        assert m_nt["tested_tree_diff"] is None

        # 3. Dirty host worktree -> complete=False, tested_tree_oid=None, all diff arrays None
        (wt / "app" / "x.py").write_text("X = 2\n", encoding="utf-8")
        res_dirty = sandbox.run_verify(
            wt,
            _manifest_dump_cmd(),
            verify_context=VerifyContext(
                target_branch="main", target_sha=base_sha, head_sha=head_sha
            ),
        )
        assert res_dirty.succeeded, res_dirty.stderr
        out_dirty = json.loads(res_dirty.stdout)
        assert not Path(out_dirty["path"]).exists()
        m_dirty = out_dirty["manifest"]
        assert m_dirty["complete"] is False
        assert m_dirty["tested_tree_oid"] is None
        assert m_dirty["source_changes"] is None
        assert m_dirty["target_drift"] is None
        assert m_dirty["tested_tree_diff"] is None
        _git(wt, "checkout", "--", "app/x.py")

        # 4. Zero merge-bases (unrelated orphan branch) -> complete=False, merge_base=None,
        #    source_changes=None, target_drift=None (tested_tree_diff still computed)
        orphan_wt = tmp_path / "orphan-wt"
        _git(temp_repo, "worktree", "add", "--orphan", "-b", "orphan-target", str(orphan_wt))
        try:
            (orphan_wt / "orphan.txt").write_text("ORPHAN\n", encoding="utf-8")
            _git(orphan_wt, "add", "orphan.txt")
            _git(orphan_wt, "commit", "-m", "orphan root")
            orphan_sha = _git(orphan_wt, "rev-parse", "HEAD")
        finally:
            _git(temp_repo, "worktree", "remove", "--force", str(orphan_wt))

        res_zero_mb = sandbox.run_verify(
            wt,
            _manifest_dump_cmd(),
            verify_context=VerifyContext(
                target_branch="orphan-target",
                target_sha=orphan_sha,
                head_sha=head_sha,
            ),
        )
        assert res_zero_mb.succeeded, res_zero_mb.stderr
        m_zmb = json.loads(res_zero_mb.stdout)["manifest"]
        assert m_zmb["complete"] is False
        assert m_zmb["merge_base_sha"] is None
        assert m_zmb["source_changes"] is None
        assert m_zmb["target_drift"] is None
        assert isinstance(m_zmb["tested_tree_diff"], list)

        # 5. Multiple merge-bases (criss-cross merge DAG) -> complete=False, merge_base=None,
        #    source_changes=None, target_drift=None
        cc_wt = tmp_path / "criss-cross-wt"
        _git(temp_repo, "worktree", "add", "-b", "cc-a", str(cc_wt), "main")
        try:
            (cc_wt / "a1.txt").write_text("a1\n", encoding="utf-8")
            _git(cc_wt, "add", "a1.txt")
            _git(cc_wt, "commit", "-m", "a1")
            a1 = _git(cc_wt, "rev-parse", "HEAD")

            _git(cc_wt, "checkout", "-b", "cc-b", "main")
            (cc_wt / "b1.txt").write_text("b1\n", encoding="utf-8")
            _git(cc_wt, "add", "b1.txt")
            _git(cc_wt, "commit", "-m", "b1")
            b1 = _git(cc_wt, "rev-parse", "HEAD")

            # Cross-merge both directions so cc-a and cc-b share TWO merge-bases (a1 and b1)
            _git(cc_wt, "merge", "--no-ff", "--no-edit", a1)
            cc_b_tip = _git(cc_wt, "rev-parse", "HEAD")

            _git(cc_wt, "checkout", "cc-a")
            _git(cc_wt, "merge", "--no-ff", "--no-edit", b1)
            cc_a_tip = _git(cc_wt, "rev-parse", "HEAD")

            mbs = _git(cc_wt, "merge-base", "--all", cc_a_tip, cc_b_tip).splitlines()
            assert len(mbs) == 2

            res_multi_mb = sandbox.run_verify(
                cc_wt,
                _manifest_dump_cmd(),
                verify_context=VerifyContext(
                    target_branch="cc-b",
                    target_sha=cc_b_tip,
                    head_sha=cc_a_tip,
                ),
            )
            assert res_multi_mb.succeeded, res_multi_mb.stderr
            m_mmb = json.loads(res_multi_mb.stdout)["manifest"]
            assert m_mmb["complete"] is False
            assert m_mmb["merge_base_sha"] is None
            assert m_mmb["source_changes"] is None
            assert m_mmb["target_drift"] is None
            assert isinstance(m_mmb["tested_tree_diff"], list)
        finally:
            _git(temp_repo, "worktree", "remove", "--force", str(cc_wt))

        # 6. Unsupported Git status (e.g., 'U' or diff error) -> complete=False, unprovable=None
        real_run_git = sandbox._run_git

        def _inject_unsupported_diff(
            args: list[str], **kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            if "diff" in args and "--raw" in args:
                fake_out = ":100644 100644 " + ("1" * 40) + " " + ("2" * 40) + " U\x00app/x.py\x00"
                return subprocess.CompletedProcess(args, 0, stdout=fake_out, stderr="")
            return real_run_git(args, **kwargs)

        monkeypatch.setattr(sandbox, "_run_git", _inject_unsupported_diff)
        res_unsup = sandbox.run_verify(
            wt,
            _manifest_dump_cmd(),
            verify_context=VerifyContext(
                target_branch="main", target_sha=base_sha, head_sha=head_sha
            ),
        )
        assert res_unsup.succeeded, res_unsup.stderr
        m_unsup = json.loads(res_unsup.stdout)["manifest"]
        assert m_unsup["complete"] is False
        assert m_unsup["source_changes"] is None
        assert m_unsup["target_drift"] is None
        assert m_unsup["tested_tree_diff"] is None
        monkeypatch.setattr(sandbox, "_run_git", real_run_git)

        # 7. Cleanup happens unconditionally even when verify_cmd exits non-zero
        fail_cmd = (
            "python3 -c 'import os; print(os.environ[\"FORGECRUISE_CHANGED_FILES_FILE\"])' "
            "&& exit 3"
        )
        res_fail = sandbox.run_verify(
            wt,
            fail_cmd,
            verify_context=VerifyContext(
                target_branch="main", target_sha=base_sha, head_sha=head_sha
            ),
        )
        assert not res_fail.succeeded and res_fail.exit_code == 3
        failed_manifest_path = Path(res_fail.stdout.strip())
        assert not failed_manifest_path.exists()
        assert not failed_manifest_path.parent.exists()

        # 8. Control characters in VerifyContext.target_sha fail closed
        with pytest.raises(WorkspaceError, match="target_sha"):
            sandbox.run_verify(wt, "true", verify_context=VerifyContext(target_sha="abc\ndef"))
    finally:
        sandbox.cleanup_worktree(wt)


def test_escalated_profile_unifies_context_execution_and_invalidates_handoff_reuse(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Unified plan syncs FORGECRUISE_VERIFY_PROFILE across 2 commands & invalidates handoff."""
    _create_branch(temp_repo, "feat/escalate-reuse")
    spec_marker = temp_repo.parent / "escalate_reuse_runs.log"
    if spec_marker.exists():
        spec_marker.unlink()
    spec_cmd = (
        f'python3 -c \'import os; p = os.environ.get("FORGECRUISE_VERIFY_PROFILE"); '
        f'open("{spec_marker}", "a").write(f"SPEC:{{p}}\\n"); print(f"SPEC:{{p}}")\''
    )
    strict_cmd = (
        f'python3 -c \'import os; p = os.environ.get("FORGECRUISE_VERIFY_PROFILE"); '
        f'open("{spec_marker}", "a").write(f"PROFILE:{{p}}\\n"); print(f"PROFILE:{{p}}")\''
    )
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "default_verify_cmd": "echo base_cmd",
            "verify_timeout_sec": 300,
            "verify_profiles": [
                VerifyProfileRule(
                    name="fast-dev",
                    branches=["feat/*"],
                    rank=10,
                    default_verify_cmd="echo fast_cmd",
                    timeout_sec=360,
                ),
                VerifyProfileRule(
                    name="strict-audit",
                    branches=["release/*"],
                    rank=50,
                    default_verify_cmd=strict_cmd,
                    timeout_sec=720,
                ),
            ],
        }
    )
    save_config(temp_repo, cfg)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="escalate-reuse",
        title="Escalated profile reuse invalidation",
        target_branch="feat/escalate-reuse",
        allowed_paths=["app/"],
        verify_cmd=spec_cmd,
    )
    spec_store.mark_ready(spec.id)

    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=MockRunner(),
        host=host,
    )

    low_profile_fp = engine.runtime.resolve_verify_profile(spec, stage="converge")
    engine.set_verify_profile(spec.id, profile="strict-audit")
    high_profile_fp = engine.runtime.resolve_verify_profile(spec, stage="converge")
    assert high_profile_fp != low_profile_fp

    # Both distinct commands in the escalated 2-tuple see FORGECRUISE_VERIFY_PROFILE=strict-audit
    # and share the max(spec_timeout=360, profile_timeout=720)=720 budget.
    plan = engine.runtime.resolve_verify_plan(spec, stage="converge")
    assert plan.profile_name == "strict-audit"
    assert plan.timeout_sec == 720
    assert len(plan.commands) == 2
    assert plan.commands == (spec_cmd, strict_cmd)

    branch_name = f"fc/{spec.id}-{spec.slug}"
    wt, _base = sandbox.prepare_worktree(spec.id, branch_name, spec.target_branch)
    try:
        (wt / "app" / "esc_reuse.py").write_text("X = 1\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "fix: escalated reuse test")
        res = engine.verify_worktree(spec, wt, stage="converge")
        assert res.succeeded, res.stderr
        assert "SPEC:strict-audit" in res.stdout
        assert "PROFILE:strict-audit" in res.stdout
    finally:
        sandbox.cleanup_worktree(wt)

    # Actual converge_spec handoff reuse MUST be invalidated by escalation and run BOTH commands!
    spec_marker.unlink()
    pr = host.ensure_pull_request(
        spec=spec,
        branch_name=branch_name,
        target_branch=spec.target_branch,
        head_sha=head_sha,
        body="test pr",
        force_push=True,
    )
    stale_handoff = HandoffEnvelope(
        project_id=cfg.project_name,
        spec_id=spec.id,
        spec_sha=compute_spec_sha(spec),
        executor_host=cfg.resolved_host_id(),
        stage=HandoffStage.HANDOFF,
        state=HandoffState.READY_FOR_CONVERGE,
        branch_name=branch_name,
        pr_number=pr.number,
        pr_url=pr.url,
        head_sha=head_sha,
        reviewed_head_sha=head_sha,
        review_profile=engine.runtime.resolve_review_profile(stage="converge", spec=spec),
        verify_profile=low_profile_fp,
    )
    conv_run = engine.converge_spec(
        spec,
        handoff=stale_handoff,
        pr=pr,
        resume_verified_head_sha=head_sha,
    )
    assert conv_run.phase == RunPhase.MERGED, conv_run.status_reason
    assert spec_marker.read_text(encoding="utf-8").splitlines() == [
        "SPEC:strict-audit",
        "PROFILE:strict-audit",
    ]
