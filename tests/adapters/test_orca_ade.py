"""Offline unit and adapter tests for Orca ADE client, worktree sandbox, and agent runner."""

from __future__ import annotations

import inspect
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from forgecruise.ade.orca import (
    OrcaAgentRunner,
    OrcaCLIClient,
    OrcaCLIError,
    OrcaWorktreeObserver,
    OrcaWorktreeSandbox,
    resolve_orca_cli_bin,
)
from forgecruise.config import (
    ConfigError,
    OrcaConfig,
    ProjectConfig,
    SandboxKind,
    WorkspaceContext,
    WorkspaceMode,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.factory import EngineFactory
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodeAnchor,
    CodingRequest,
    FindingSeverity,
    LedgerResolutionVerdict,
    Lesson,
    LessonStatus,
    NeedsHumanGate,
    ReasoningEffort,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.ports import AgentRunner, WorkspaceSandbox, WorktreeObserver
from forgecruise.runners.codex import RunnerExecutionError, RunnerTimeoutError
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError


def _sample_spec() -> SpecContract:
    return SpecContract(
        id="FEAT-009",
        slug="orca-ade",
        title="Add Orca ADE sandbox and runner backend",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=False,
        allowed_paths=["app/"],
        body_markdown="## Goal\nImplement feature safely inside app/.\n",
    )


def _sample_lesson() -> Lesson:
    return Lesson(
        id="LES-042",
        title="Always guard empty inputs before indexing",
        status=LessonStatus.ACTIVE,
        applies_to_kinds=[SpecKind.FEAT, SpecKind.FIX],
        path_globs=["app/**"],
        cue="Editing app/calculator.py",
        guidance="Check for empty collections before indexing element zero.",
        counterexample="Indexing items[0] directly raises IndexError.",
    )


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_resolve_orca_cli_bin_precedence_and_linux_gnome_guard() -> None:
    def _which_gnome(name: str) -> str | None:
        mapping = {
            "orca": "/usr/bin/orca",
            "orca-ide": "/opt/orca/bin/orca-ide",
            "orca-dev": "/opt/orca/bin/orca-dev",
            "custom-orca": "/opt/custom/orca",
        }
        return mapping.get(name)

    # 1. Explicit cli_bin beats everything
    assert (
        resolve_orca_cli_bin(
            "custom-orca",
            env={"ORCA_CLI_COMMAND": "/opt/env/orca", "ORCA_DEV_REPO_ROOT": "/dev/orca"},
            platform="linux",
            which_fn=_which_gnome,
        )
        == "/opt/custom/orca"
    )

    # 2. ORCA_CLI_COMMAND beats ORCA_DEV_REPO_ROOT and defaults
    assert (
        resolve_orca_cli_bin(
            None,
            env={"ORCA_CLI_COMMAND": "custom-orca", "ORCA_DEV_REPO_ROOT": "/dev/orca"},
            platform="linux",
            which_fn=_which_gnome,
        )
        == "/opt/custom/orca"
    )

    # 3. ORCA_DEV_REPO_ROOT selects orca-dev
    assert (
        resolve_orca_cli_bin(
            None,
            env={"ORCA_DEV_REPO_ROOT": "/opt/orca-src"},
            platform="linux",
            which_fn=_which_gnome,
        )
        == "/opt/orca/bin/orca-dev"
    )

    # 4. Linux outside Orca-managed terminal ALWAYS selects orca-ide (never /usr/bin/orca)
    assert (
        resolve_orca_cli_bin(None, env={}, platform="linux", which_fn=_which_gnome)
        == "/opt/orca/bin/orca-ide"
    )

    # 5. Linux inside Orca terminal still refuses GNOME /usr/bin/orca and falls back to orca-ide
    assert (
        resolve_orca_cli_bin(
            None,
            env={"ORCA_TERMINAL_HANDLE": "term_123"},
            platform="linux",
            which_fn=_which_gnome,
        )
        == "/opt/orca/bin/orca-ide"
    )

    # 6. Explicit /usr/bin/orca on Linux is explicitly refused
    with pytest.raises(OrcaCLIError, match="GNOME"):
        resolve_orca_cli_bin("/usr/bin/orca", env={}, platform="linux", which_fn=_which_gnome)

    # 7. Non-Linux platform uses bare `orca` when no higher-precedence env is set
    assert (
        resolve_orca_cli_bin(
            None,
            env={},
            platform="darwin",
            which_fn=lambda name: f"/usr/local/bin/{name}",
        )
        == "/usr/local/bin/orca"
    )


def test_orca_cli_client_env_hygiene_retry_and_forbid_open() -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []
    sleeps: list[float] = []

    def fake_run(
        argv: list[str], *, env: dict[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        calls.append((list(argv), dict(env)))
        if len(calls) < 3:
            err = {"ok": False, "error": {"code": "runtime_unavailable", "message": "busy"}}
            return subprocess.CompletedProcess(argv, 1, stdout=json.dumps(err), stderr="")
        ok = {"ok": True, "result": {"app": {"running": True}}}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(ok), stderr="")

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        environment="paired-dev",
        runner_fn=fake_run,
        sleep_fn=sleeps.append,
        base_env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/tmp/fakehome",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "XDG_CONFIG_HOME": "/tmp/fakehome/.config",
            "ORCA_CLI_COMMAND": "/opt/orca/bin/orca-ide",
            "ORCA_TERMINAL_HANDLE": "term_abc",
            "ORCA_ENVIRONMENT": "local",
            "ORCA_DEV_REPO_ROOT": "/opt/orca-src",
            "GH_TOKEN": "ghs_secret_must_strip",
            "GITHUB_TOKEN": "ghp_secret_must_strip",
            "FORGECRUISE_GITHUB_APP_PRIVATE_KEY": "pem_secret_must_strip",
            "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_B64": "b64_secret_must_strip",
            "OPENAI_API_KEY": "sk_secret_must_strip",
            "GITLAB_TOKEN": "glpat_secret_must_strip",
        },
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=3,
        retry_delay_sec=0.5,
    )

    payload = client.status()
    assert payload["result"]["app"]["running"] is True
    assert len(calls) == 3
    assert sleeps == [0.5, 0.5]
    # Never invokes `orca open`
    assert all("open" not in argv for argv, _ in calls)
    # Propagates --environment before --json
    assert calls[0][0] == [
        "/opt/orca/bin/orca-ide",
        "status",
        "--environment",
        "paired-dev",
        "--json",
    ]
    # IPC env vars preserved, secrets stripped
    seen_env = calls[0][1]
    for keep_key in (
        "ORCA_CLI_COMMAND",
        "ORCA_TERMINAL_HANDLE",
        "ORCA_ENVIRONMENT",
        "ORCA_DEV_REPO_ROOT",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "HOME",
        "PATH",
    ):
        assert keep_key in seen_env
    for secret_key in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY",
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_B64",
        "OPENAI_API_KEY",
        "GITLAB_TOKEN",
    ):
        assert secret_key not in seen_env

    # Explicit refusal to invoke `orca open` or implicit `worktree rm current/active`
    with pytest.raises(OrcaCLIError, match="orca open"):
        client.run_json(["open"])
    with pytest.raises(OrcaCLIError, match="implicit selector"):
        client.worktree_rm("current")
    with pytest.raises(OrcaCLIError, match="implicit selector"):
        client.worktree_rm("active")


def test_orca_worktree_sandbox_lifecycle_status_references_and_cleanup(
    temp_repo: Path, tmp_path: Path
) -> None:
    recorded_cmds: list[list[str]] = []
    orca_wt_root = tmp_path / "orca-worktrees"
    orca_wt_root.mkdir()
    created_paths: dict[str, Path] = {}
    repo_registered = False

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal repo_registered
        recorded_cmds.append(list(argv))
        sub = argv[1:3]
        if sub == ["repo", "list"]:
            repos = [{"id": "repo-1", "path": str(temp_repo.resolve())}] if repo_registered else []
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"ok": True, "result": {"repos": repos}}), stderr=""
            )
        if sub == ["repo", "add"]:
            repo_registered = True
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"repo": {"id": "repo-1"}}}),
                stderr="",
            )
        if sub == ["worktree", "create"]:
            name_idx = argv.index("--name") + 1
            base_idx = argv.index("--base-branch") + 1
            wt_name = argv[name_idx]
            base_branch = argv[base_idx]
            wt_dir = orca_wt_root / f"{wt_name}-{len(created_paths)}"
            # Simulate Orca creating a real git worktree on a detached/temp branch
            _git(
                temp_repo,
                "worktree",
                "add",
                "--detach",
                str(wt_dir),
                base_branch,
            )
            wt_id = f"repo-1::{wt_dir}"
            created_paths[wt_id] = wt_dir
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {"worktree": {"id": wt_id, "path": str(wt_dir)}},
                    }
                ),
                stderr="",
            )
        if sub == ["worktree", "list"]:
            items = []
            for wt_id, wt_dir in created_paths.items():
                branch = _git(wt_dir, "symbolic-ref", "--short", "-q", "HEAD")
                items.append({"id": wt_id, "path": str(wt_dir), "branch": branch})
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"worktrees": items}}),
                stderr="",
            )
        if sub == ["worktree", "set"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"ok": True, "result": {}}), stderr=""
            )
        if sub == ["reference", "add"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"ok": True, "result": {}}), stderr=""
            )
        if sub == ["worktree", "rm"]:
            wt_idx = argv.index("--worktree") + 1
            sel = argv[wt_idx]
            assert sel.startswith("id:repo-1::")
            raw_id = sel[len("id:") :]
            wt_dir = created_paths.pop(raw_id, None)
            if wt_dir and wt_dir.exists():
                _git(temp_repo, "worktree", "remove", "--force", str(wt_dir))
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"ok": True, "result": {"removed": True}}), stderr=""
            )
        raise AssertionError(f"Unexpected Orca command: {argv}")

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=fake_orca,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
    )
    sandbox = OrcaWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/", ".github/", ".forgecruise/"],
        orca_config=OrcaConfig(setup_policy="skip", auto_register_repo=True),
        client=client,
    )
    assert isinstance(sandbox, WorkspaceSandbox)

    # 1. prepare_worktree auto-registers repo, creates background worktree, aligns exact branch
    wt_path, base_sha = sandbox.prepare_worktree("FEAT-009", "fc/FEAT-009-orca-ade", "main")
    assert wt_path.is_dir()
    assert _git(wt_path, "symbolic-ref", "--short", "HEAD") == "fc/FEAT-009-orca-ade"
    assert sandbox.get_head_sha(wt_path) == base_sha
    # ADE UI hooks live on WorktreeObserver, never on WorkspaceSandbox
    assert not hasattr(sandbox, "report_worktree_status")
    assert not hasattr(sandbox, "attach_worktree_reference")
    assert not hasattr(sandbox, "get_worktree_metadata")

    observer = OrcaWorktreeObserver(sandbox, client=client)
    assert isinstance(observer, WorktreeObserver)
    assert observer.worktree_metadata(wt_path) == {
        "ade_provider": "orca",
        "ade_workspace_ref": f"repo-1::{wt_path}",
    }
    create_cmd = next(cmd for cmd in recorded_cmds if cmd[1:3] == ["worktree", "create"])
    assert "--no-parent" in create_cmd
    assert "--setup" in create_cmd and "skip" in create_cmd
    assert "--activate" not in create_cmd
    assert "--run-hooks" not in create_cmd

    # 2. Status updates map to Orca statuses and set --unread on needs_human=True
    observer.on_worktree_status(wt_path, status="in_progress", comment="Coding")
    observer.on_worktree_status(wt_path, status="in_review", comment="Review round 0")
    observer.on_worktree_status(
        wt_path,
        status="needs_human",
        comment="Awaiting PR approval",
        needs_human=True,
    )
    set_cmds = [cmd for cmd in recorded_cmds if cmd[1:3] == ["worktree", "set"]]
    assert any("--workspace-status" in c and "in-progress" in c and "--read" in c for c in set_cmds)
    assert any("--workspace-status" in c and "in-review" in c and "--read" in c for c in set_cmds)
    assert any("--workspace-status" in c and "in-review" in c and "--unread" in c for c in set_cmds)

    # 3. Cross-platform PR/MR URLs attach via `orca reference add`
    for pr_url in (
        "https://github.com/org/repo/pull/12",
        "https://gitlab.example.com/org/repo/-/merge_requests/34",
        "https://bitbucket.example.com/projects/ENG/repos/repo/pull-requests/56",
    ):
        observer.on_worktree_reference(wt_path, url=pr_url)
    ref_cmds = [cmd for cmd in recorded_cmds if cmd[1:3] == ["reference", "add"]]
    assert len(ref_cmds) == 3
    assert all(f"id:repo-1::{wt_path}" in cmd for cmd in ref_cmds)

    # 4. Commit a change on branch and verify checkout_existing_branch & prepare_promotion_worktree
    (wt_path / "app" / "orca_feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    feature_sha = sandbox.commit_all(wt_path, "feat: add feature")
    assert feature_sha != base_sha

    # Reuses existing Orca worktree cleanly without resetting commits
    reused_path, merge_base = sandbox.checkout_existing_branch(
        "FEAT-009", "fc/FEAT-009-orca-ade", "main"
    )
    assert reused_path == wt_path
    assert merge_base == base_sha
    assert sandbox.get_head_sha(reused_path) == feature_sha

    promo_path, promo_base, promo_head = sandbox.prepare_promotion_worktree(
        "PROMO-001", "fc/FEAT-009-orca-ade", "main"
    )
    assert promo_path == wt_path
    assert promo_base == base_sha
    assert promo_head == feature_sha

    # 5. cleanup_worktree uses explicit id:<ref> and never passes current/active
    sandbox.cleanup_worktree(wt_path)
    assert not wt_path.exists()
    rm_cmds = [cmd for cmd in recorded_cmds if cmd[1:3] == ["worktree", "rm"]]
    assert len(rm_cmds) == 1
    assert f"id:repo-1::{wt_path}" in rm_cmds[0]
    assert "--force" in rm_cmds[0]
    assert "current" not in rm_cmds[0] and "active" not in rm_cmds[0]

    # 6. Transient UI failure in report_worktree_status / attach_worktree_reference is non-fatal
    def failing_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv, 1, stdout='{"ok": false, "error": "ui_offline"}', stderr=""
        )

    flaky_client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=failing_orca,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=0,
    )
    flaky_sandbox = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=flaky_client)
    flaky_observer = OrcaWorktreeObserver(flaky_sandbox, client=flaky_client)
    flaky_observer.on_worktree_status(temp_repo, status="in_review", comment="non-fatal")
    flaky_observer.on_worktree_reference(temp_repo, url="https://github.com/org/repo/pull/99")


def test_orca_agent_runner_chat_continuity_fallback_timeout_and_isolated_review(
    tmp_path: Path,
) -> None:
    spec = _sample_spec()
    lesson = _sample_lesson()
    calls: list[list[str]] = []
    send_should_fence = False
    wait_should_timeout = False
    fake_now = [0.0]

    def monotonic_fn() -> float:
        return fake_now[0]

    def sleep_fn(sec: float) -> None:
        fake_now[0] += sec

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        sub = argv[1:3]
        if sub == ["agent", "launch"]:
            prompt = argv[argv.index("--prompt") + 1]
            if "Independent Code Review" in prompt:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "launch": {
                                    "outcome": {
                                        "kind": "structured",
                                        "handle": "orca_session_id:rev-1",
                                    },
                                    "prompt": {"requestId": "req-rev-1"},
                                }
                            },
                        }
                    ),
                    stderr="",
                )
            if "Independent Skeptic Verifier" in prompt:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "launch": {
                                    "outcome": {
                                        "kind": "structured",
                                        "handle": "orca_session_id:skep-1",
                                    },
                                    "prompt": {"requestId": "req-skep-1"},
                                }
                            },
                        }
                    ),
                    stderr="",
                )
            sess_id = "orca_session_id:code-2" if send_should_fence else "orca_session_id:code-1"
            req_id = "req-code-2" if send_should_fence else "req-code-1"
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "launch": {
                                "outcome": {"kind": "structured", "handle": sess_id},
                                "prompt": {"requestId": req_id},
                            }
                        },
                    }
                ),
                stderr="",
            )
        if sub == ["agent", "send"]:
            if send_should_fence:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"ok": True, "result": {"requestId": "req-fenced"}}),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"requestId": "req-autofix-1"}}),
                stderr="",
            )
        if sub == ["agent", "wait"]:
            req_id = argv[3]
            if wait_should_timeout:
                fake_now[0] += 50.0
                return subprocess.CompletedProcess(
                    argv,
                    2,
                    stdout=json.dumps({"ok": False, "result": {"status": "timed_out"}}),
                    stderr="",
                )
            if req_id == "req-fenced":
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout=json.dumps({"ok": False, "result": {"status": "fenced"}}),
                    stderr="",
                )
            fake_now[0] += 0.2
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"status": "done", "outcome": "success"}}),
                stderr="",
            )
        if sub == ["agent", "cancel"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"status": "cancelled"}}),
                stderr="",
            )
        if sub == ["agent", "read"]:
            sess = argv[3]
            if sess == "orca_session_id:rev-1":
                body = json.dumps(
                    {
                        "summary": "Found one major issue.",
                        "findings": [
                            {
                                "severity": "major",
                                "category": "correctness",
                                "file_path": "app/service.py",
                                "line": 12,
                                "title": "Unhandled empty list",
                                "detail": "Guard empty list before indexing.",
                            }
                        ],
                    }
                )
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {"entries": [{"role": "assistant", "text": body}]},
                        }
                    ),
                    stderr="",
                )
            if sess == "orca_session_id:skep-1":
                body = json.dumps(
                    {
                        "summary": "Refuted false positive.",
                        "verdicts": [
                            {
                                "finding_id": "run-1-r0-f1",
                                "confirmed": False,
                                "adjusted_severity": None,
                                "rationale": "Caller guarantees non-empty list.",
                            }
                        ],
                    }
                )
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"ok": True, "result": {"lastReply": body}}),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "entries": [
                                {"role": "user", "text": "prompt"},
                                {"role": "assistant", "text": f"Completed in {sess}"},
                            ]
                        },
                    }
                ),
                stderr="",
            )
        raise AssertionError(f"Unexpected Orca command: {argv}")

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=fake_orca,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
    )
    with pytest.raises(ConfigError, match="coding_model"):
        OrcaConfig(coding_agent="antigravity", coding_model="gemini-pro")  # type: ignore[call-arg]

    runner = OrcaAgentRunner(
        orca_config=OrcaConfig(
            coding_agent="antigravity",
            turn_timeout_sec=120,
        ),
        model="gemini-pro",
        effort=ReasoningEffort.HIGH,
        client=client,
        coding_timeout_sec=1800,
        review_timeout_sec=900,
        monotonic_fn=monotonic_fn,
        sleep_fn=sleep_fn,
    )
    assert isinstance(runner, AgentRunner)
    # Epistemic Isolation: run_review signature strictly forbids `lessons`
    assert "lessons" not in inspect.signature(runner.run_review).parameters

    # 1. Coding round 0 launches fresh session with lessons injected
    res0 = runner.run_coding(
        CodingRequest(
            run_id="run-1",
            spec=spec,
            worktree_path=tmp_path,
            base_sha="a" * 40,
            round_num=0,
        ),
        [lesson],
    )
    assert res0.session_ref == "orca_session_id:code-1"
    assert "orca_session_id:code-1" in res0.summary
    launch_argv = calls[0]
    assert launch_argv[1:3] == ["agent", "launch"]
    assert "--agent" in launch_argv and "antigravity" in launch_argv
    assert "--surface" in launch_argv and "chat" in launch_argv
    assert "--model" in launch_argv and "gemini-pro" in launch_argv
    assert "--effort" in launch_argv and "high" in launch_argv
    assert "LES-042" in launch_argv[launch_argv.index("--prompt") + 1]

    # 2. Auto-Fix round with session_ref continues SAME visible chat via `agent send`
    calls.clear()
    res1 = runner.run_coding(
        CodingRequest(
            run_id="run-1",
            spec=spec,
            worktree_path=tmp_path,
            base_sha="a" * 40,
            round_num=1,
            is_autofix=True,
            session_ref=res0.session_ref,
        ),
        [lesson],
    )
    assert res1.session_ref == "orca_session_id:code-1"
    assert calls[0][1:3] == ["agent", "read"]
    assert calls[1][1:3] == ["agent", "send"]
    assert calls[1][3] == "orca_session_id:code-1"
    assert calls[2][1:3] == ["agent", "wait"]
    assert calls[3][1:3] == ["agent", "read"]

    # 3. Fenced session falls back cleanly to a fresh `agent launch`
    calls.clear()
    send_should_fence = True
    res_fallback = runner.run_coding(
        CodingRequest(
            run_id="run-1",
            spec=spec,
            worktree_path=tmp_path,
            base_sha="a" * 40,
            round_num=2,
            is_autofix=True,
            session_ref="orca_session_id:code-1",
        ),
        [lesson],
    )
    assert res_fallback.session_ref == "orca_session_id:code-2"
    assert [c[1:3] for c in calls] == [
        ["agent", "read"],
        ["agent", "send"],
        ["agent", "wait"],
        ["agent", "launch"],
        ["agent", "wait"],
        ["agent", "read"],
    ]
    send_should_fence = False

    # 4. Orca ADE is strictly Coding/Auto-Fix only: run_review raises clear error without CLI calls
    calls.clear()
    with pytest.raises(RunnerExecutionError, match="Coding/Auto-Fix sessions only"):
        runner.run_review(
            ReviewRequest(
                run_id="run-1",
                spec=spec,
                worktree_path=tmp_path,
                base_sha="a" * 40,
                head_sha="b" * 40,
                round_num=0,
                diff_text="+x = 1\n",
                changed_files=["app/service.py"],
            )
        )
    assert calls == []

    # 5. Timeout raises RunnerTimeoutError with bounded partial output & precedence
    calls.clear()
    wait_should_timeout = True
    with pytest.raises(RunnerTimeoutError) as exc_info:
        runner.run_coding(
            CodingRequest(
                run_id="run-1",
                spec=spec,
                worktree_path=tmp_path,
                base_sha="a" * 40,
                round_num=0,
                timeout_sec=45,
            ),
            [lesson],
        )
    assert exc_info.value.timeout_sec == 45
    assert exc_info.value.elapsed_ms >= 45000
    assert "Completed in orca_session_id:code-1" in exc_info.value.partial_output


def test_workflow_engine_rejects_orca_reviewer_worktree_mutation(
    temp_repo: Path, tmp_path: Path
) -> None:
    """When OrcaAgentRunner is used for review and mutates the worktree, engine rejects it."""
    specs_root = temp_repo / "specs"
    spec_store = FilesystemSpecStore(specs_root, repo_root=temp_repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="guard-review-ro",
        target_branch="main",
        allowed_paths=["app/"],
        spec_review=False,
    )
    spec_store.mark_ready(spec.id)

    cfg = ProjectConfig(
        project_name="orca-ro-test",
        default_branch="main",
        protected_branches=["main"],
        default_verify_cmd="true",
    )

    mutated_worktrees: list[Path] = []

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        sub = argv[1:3]
        if sub == ["agent", "launch"]:
            wt_sel = argv[argv.index("--worktree") + 1]
            wt_dir = Path(wt_sel.removeprefix("path:"))
            prompt = argv[argv.index("--prompt") + 1]
            if "Independent Code Review" in prompt:
                # Rogue reviewer mutates a file inside the worktree
                (wt_dir / "app" / "rogue_review_edit.py").write_text(
                    "MUTATED = True\n", encoding="utf-8"
                )
                mutated_worktrees.append(wt_dir)
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "orcaSessionId": "orca_session_id:rev-mut",
                                "requestId": "req-rev-mut",
                            },
                        }
                    ),
                    stderr="",
                )
            # Normal coding edit inside allowed_paths
            (wt_dir / "app" / "clean_edit.py").write_text("OK = True\n", encoding="utf-8")
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "orcaSessionId": "orca_session_id:code-mut",
                            "requestId": "req-code-mut",
                        },
                    }
                ),
                stderr="",
            )
        if sub == ["agent", "wait"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"status": "done", "outcome": "success"}}),
                stderr="",
            )
        if sub == ["agent", "cancel"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"status": "cancelled"}}),
                stderr="",
            )
        if sub == ["agent", "read"]:
            sess = argv[3]
            if sess == "orca_session_id:rev-mut":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {"lastReply": '{"summary": "Clean.", "findings": []}'},
                        }
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"lastReply": "Implemented edit."}}),
                stderr="",
            )
        raise AssertionError(f"Unexpected Orca call: {argv}")

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=fake_orca,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
    )
    orca_runner = OrcaAgentRunner(orca_config=OrcaConfig(), client=client)

    from forgecruise.workspace import GitWorktreeSandbox

    class _RogueHeadlessReviewer(MockRunner):
        def run_review(self, request: ReviewRequest, *, stop_event: Any = None) -> ReviewResult:
            _ = stop_event
            (request.worktree_path / "app" / "rogue_review_edit.py").write_text(
                "MUTATED = True\n", encoding="utf-8"
            )
            mutated_worktrees.append(request.worktree_path)
            return ReviewResult(summary="Clean.", passed=True, findings=[])

    with RuntimeStore(tmp_path / "runtime.db") as store:
        sandbox = GitWorktreeSandbox(
            temp_repo,
            protected_paths=cfg.protected_paths,
            worktrees_root=tmp_path / "worktrees",
        )
        host = LocalGitAdapter(temp_repo, store)
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=orca_runner,
            review_runner=_RogueHeadlessReviewer(),
            host=host,
        )
        runs = engine.tick(spec_id=spec.id)
        assert len(runs) == 1
        assert mutated_worktrees, "Expected rogue reviewer to mutate the worktree"
        assert runs[0].phase == RunPhase.NEEDS_HUMAN
        assert runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert (
            "mutated" in runs[0].status_reason.lower()
            or "read-only" in runs[0].status_reason.lower()
        )


def test_workflow_engine_hybrid_orca_coding_with_headless_review_runner(
    temp_repo: Path, tmp_path: Path
) -> None:
    """Hybrid Approach A: Orca coding keeps session_ref while headless reviewer stays isolated."""
    specs_root = temp_repo / "specs"
    spec_store = FilesystemSpecStore(specs_root, repo_root=temp_repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="hybrid-orca",
        target_branch="main",
        allowed_paths=["app/"],
        spec_review=False,
    )
    spec_store.mark_ready(spec.id)

    cfg = ProjectConfig(
        project_name="hybrid-orca-test",
        default_branch="main",
        protected_branches=["main"],
        default_verify_cmd="true",
    )

    orca_calls: list[list[str]] = []
    orca_wt_root = tmp_path / "orca-wt"
    orca_wt_root.mkdir()
    created_paths: dict[str, Path] = {}

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        orca_calls.append(list(argv))
        sub = argv[1:3]
        if sub == ["repo", "list"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {"repos": [{"id": "repo-h", "path": str(temp_repo.resolve())}]},
                    }
                ),
                stderr="",
            )
        if sub == ["worktree", "create"]:
            wt_dir = orca_wt_root / "FEAT-HYB"
            _git(temp_repo, "worktree", "add", "--detach", str(wt_dir), "main")
            wt_id = f"repo-h::{wt_dir}"
            created_paths[wt_id] = wt_dir
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {"ok": True, "result": {"worktree": {"id": wt_id, "path": str(wt_dir)}}}
                ),
                stderr="",
            )
        if sub in (["worktree", "set"], ["reference", "add"]):
            return subprocess.CompletedProcess(
                argv, 0, stdout='{"ok": true, "result": {}}', stderr=""
            )
        if sub == ["agent", "launch"]:
            wt_sel = argv[argv.index("--worktree") + 1]
            wt_dir = Path(wt_sel.split("::", 1)[1])
            (wt_dir / "app" / "hybrid.py").write_text("V = 1\n", encoding="utf-8")
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "orcaSessionId": "orca_session_id:hyb-chat",
                            "requestId": "req-hyb-0",
                        },
                    }
                ),
                stderr="",
            )
        if sub == ["agent", "send"]:
            # Auto-Fix in SAME chat session updates the file
            wt_dir = next(iter(created_paths.values()))
            (wt_dir / "app" / "hybrid.py").write_text("V = 2\n", encoding="utf-8")
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"requestId": "req-hyb-1"}}),
                stderr="",
            )
        if sub == ["agent", "wait"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout='{"ok": true, "result": {"status": "done", "outcome": "success"}}',
                stderr="",
            )
        if sub == ["agent", "cancel"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"status": "cancelled"}}),
                stderr="",
            )
        if sub == ["agent", "read"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout='{"ok": true, "result": {"lastReply": "Applied change."}}',
                stderr="",
            )
        raise AssertionError(f"Unexpected Orca call: {argv}")

    class _HeadlessStubReviewer:
        def __init__(self) -> None:
            self.review_calls: list[ReviewRequest] = []

        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> Any:
            raise AssertionError("Headless reviewer must not be called for coding")

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            self.review_calls.append(request)
            if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
                return ReviewResult(summary="Confirmed.", findings=[], verdicts=[])
            if request.review_mode == ReviewMode.FULL:
                return ReviewResult(
                    summary="Update constant V to 2.",
                    findings=[
                        ReviewFinding(
                            id=f"{request.run_id}-r0-f1",
                            run_id=request.run_id,
                            round_num=0,
                            severity=FindingSeverity.MAJOR,
                            file_path="app/hybrid.py",
                            line=1,
                            title="Wrong version value",
                            detail="Expected V = 2.",
                        )
                    ],
                )
            if request.review_mode == ReviewMode.LEDGER_AUDIT:
                (finding,) = request.prior_findings
                return ReviewResult(
                    summary="Version corrected.",
                    completion_status=ReviewCompletionStatus.COMPLETE,
                    ledger_resolutions=[
                        LedgerResolutionVerdict(
                            finding_id=finding.id,
                            status="resolved",
                            rationale="The auto-fix sets V to the expected value of 2.",
                            anchors=[
                                CodeAnchor(
                                    side="head",
                                    file_path="app/hybrid.py",
                                    start_line=1,
                                    end_line=1,
                                    quote="V = 2",
                                )
                            ],
                        )
                    ],
                )
            assert request.review_mode == ReviewMode.DELTA_ATTACK
            return ReviewResult(
                summary="All clean.", completion_status=ReviewCompletionStatus.COMPLETE
            )

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=fake_orca,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
    )
    sandbox = OrcaWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        orca_config=OrcaConfig(),
        client=client,
    )
    coding_runner = OrcaAgentRunner(orca_config=OrcaConfig(), client=client, sandbox=sandbox)
    headless_reviewer = _HeadlessStubReviewer()

    with RuntimeStore(tmp_path / "runtime.db") as store:
        host = LocalGitAdapter(temp_repo, store)
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            worktree_observer=OrcaWorktreeObserver(sandbox, client=client),
            runner=coding_runner,
            review_runner=headless_reviewer,
            host=host,
        )
        runs = engine.tick(spec_id=spec.id)
        assert len(runs) == 1
        run = runs[0]
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert run.ade_provider == "orca"
        assert run.coding_session_ref == "orca_session_id:hyb-chat"
        assert run.autofix_round == 1
        primary_reviews = [
            req
            for req in headless_reviewer.review_calls
            if req.review_mode != ReviewMode.SKEPTIC_VERIFY
        ]
        assert [(req.round_num, req.review_mode) for req in primary_reviews] == [
            (0, ReviewMode.FULL),
            (1, ReviewMode.LEDGER_AUDIT),
            (1, ReviewMode.DELTA_ATTACK),
        ]

    # Round 0 launched once; Round 1 Auto-Fix continued via `agent send` on same session
    assert sum(1 for c in orca_calls if c[1:3] == ["agent", "launch"]) == 1
    assert sum(1 for c in orca_calls if c[1:3] == ["agent", "send"]) == 1
    # PR reference attached and `--unread` triggered for awaiting_pr_approval
    assert any(c[1:3] == ["reference", "add"] for c in orca_calls)
    assert any(c[1:3] == ["worktree", "set"] and "--unread" in c for c in orca_calls)


def test_orca_cli_client_does_not_retry_succeeded_output_mentioning_runtime_unavailable() -> None:
    """Succeeded CLI calls whose JSON mentions `runtime_unavailable` must never be retried."""
    calls: list[list[str]] = []
    sleeps: list[float] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        sub = argv[1:3]
        if sub == ["agent", "cancel"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"status": "cancelled"}}),
                stderr="",
            )
        if sub == ["agent", "read"]:
            payload = {
                "ok": True,
                "result": {"lastReply": "Added guard for runtime_unavailable retry condition."},
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        if sub == ["agent", "launch"]:
            payload = {
                "ok": True,
                "result": {
                    "orcaSessionId": "orca_session_id:once",
                    "prompt": {
                        "requestId": "req-once",
                        "text": "Investigate runtime_unavailable error handling",
                    },
                },
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        if sub == ["status", "--json"]:
            if len(calls) == 3:
                err = {"ok": False, "error": {"code": "runtime_unavailable", "message": "warming"}}
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(err), stderr="")
            return subprocess.CompletedProcess(
                argv, 0, stdout='{"ok": true, "result": {"app": {"running": true}}}', stderr=""
            )
        raise AssertionError(f"Unexpected Orca command: {argv}")

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=fake_run,
        sleep_fn=sleeps.append,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=3,
        retry_delay_sec=0.5,
    )

    read_res = client.agent_read("orca_session_id:once")
    assert "runtime_unavailable" in read_res["result"]["lastReply"]
    assert len(calls) == 1
    assert sleeps == []

    launch_res = client.agent_launch(
        agent="antigravity",
        worktree_selector="id:repo::/tmp/wt",
        prompt="Investigate runtime_unavailable error handling",
    )
    assert launch_res["result"]["orcaSessionId"] == "orca_session_id:once"
    assert len(calls) == 2
    assert sleeps == []

    # Explicit {"ok": false} with runtime_unavailable still retries even on exit code 0
    status_res = client.status()
    assert status_res["result"]["app"]["running"] is True
    assert len(calls) == 4
    assert sleeps == [0.5]


def test_orca_worktree_sandbox_repo_selector_errors_raise_workspace_error(
    temp_repo: Path, tmp_path: Path
) -> None:
    """`_resolve_repo_selector` translates `OrcaCLIError` into `WorkspaceError` cleanly."""

    # 1. `repo list` failing with missing binary raises WorkspaceError across all entrypoints
    def missing_bin(_argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("orca-ide")

    missing_client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=missing_bin,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=0,
    )
    sandbox_missing = OrcaWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        orca_config=OrcaConfig(auto_register_repo=True),
        client=missing_client,
    )
    with pytest.raises(WorkspaceError, match="Failed to list Orca repositories"):
        sandbox_missing.prepare_worktree("FEAT-009", "fc/FEAT-009-missing", "main")
    with pytest.raises(WorkspaceError, match="Failed to list Orca repositories"):
        sandbox_missing.checkout_existing_branch("FEAT-009", "main", "main")
    with pytest.raises(WorkspaceError, match="Failed to list Orca repositories"):
        sandbox_missing.prepare_promotion_worktree("PROMO-009", "main", "main")

    # 2. `repo add` failing after empty `repo list` raises WorkspaceError
    def repo_add_fails(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        sub = argv[1:3]
        if sub == ["repo", "list"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout='{"ok": true, "result": {"repos": []}}', stderr=""
            )
        if sub == ["repo", "add"]:
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout='{"ok": false, "error": {"code": "runtime_unavailable", "message": "down"}}',
                stderr="",
            )
        raise AssertionError(f"Unexpected Orca command: {argv}")

    add_fail_client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=repo_add_fails,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=0,
    )
    sandbox_add_fail = OrcaWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        orca_config=OrcaConfig(auto_register_repo=True),
        client=add_fail_client,
    )
    with pytest.raises(WorkspaceError, match="Failed to register repository"):
        sandbox_add_fail.prepare_worktree("FEAT-009", "fc/FEAT-009-add-fail", "main")

    # 3. WorkflowEngine.tick() catches WorkspaceError cleanly without wedging RunRecord in CODING
    specs_root = temp_repo / "specs"
    spec_store = FilesystemSpecStore(specs_root, repo_root=temp_repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="orca-unavailable-no-wedge",
        target_branch="main",
        allowed_paths=["app/"],
        spec_review=False,
    )
    spec_store.mark_ready(spec.id)
    cfg = ProjectConfig(
        project_name="orca-err-test",
        default_branch="main",
        protected_branches=["main"],
        default_verify_cmd="true",
    )

    with RuntimeStore(tmp_path / "runtime-err.db") as store:
        host = LocalGitAdapter(temp_repo, store)
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox_missing,
            runner=OrcaAgentRunner(orca_config=OrcaConfig(), client=missing_client),
            host=host,
        )
        runs = engine.tick(spec_id=spec.id)
        assert len(runs) == 1
        assert runs[0].phase == RunPhase.NEEDS_HUMAN
        assert runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "Failed to list Orca repositories" in runs[0].status_reason


def test_factory_passes_identical_verify_env_and_retry_settings_to_git_and_orca_sandboxes(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`EngineFactory.build_sandbox` wires identical verify env/retry settings to both backends."""
    cache_dir = str(tmp_path / "shared-npm-cache")
    base_cfg = ProjectConfig(
        project_name="dual-verify",
        default_branch="main",
        protected_paths=["tests/"],
        verify_env_allowlist=["NO_PROXY", "npm_config_prefer_offline"],
        verify_proxy_url="http://127.0.0.1:10808",
        verify_cache_dir=cache_dir,
        verify_transient_retries=1,
        verify_total_budget_sec=240,
        orca=OrcaConfig(cli_bin="orca-ide"),
    )

    def _ctx(kind: SandboxKind) -> WorkspaceContext:
        cfg = base_cfg.model_copy(update={"sandbox": kind})
        state_dir = tmp_path / f"state-{kind.value}"
        return WorkspaceContext(
            mode=WorkspaceMode.SINGLE_REPO,
            workspace_root=temp_repo,
            control_root=temp_repo,
            project_id=None,
            config=cfg,
            specs_root=temp_repo / "specs",
            lessons_dir=temp_repo / "specs" / "lessons",
            state_dir=state_dir,
            runtime_db=state_dir / "runtime.db",
            worktrees_dir=state_dir / "worktrees",
            managed_repo_dir=None,
            target_repo=temp_repo,
            is_managed_checkout=False,
        )

    git_sb = EngineFactory.build_sandbox(_ctx(SandboxKind.GIT))
    orca_sb = EngineFactory.build_sandbox(_ctx(SandboxKind.ORCA))

    assert isinstance(git_sb, GitWorktreeSandbox)
    assert isinstance(orca_sb, OrcaWorktreeSandbox)
    for attr in (
        "verify_env_allowlist",
        "verify_proxy_url",
        "verify_cache_dir",
        "verify_transient_retries",
        "verify_total_budget_sec",
    ):
        assert getattr(git_sb, attr) == getattr(orca_sb, attr)
    assert git_sb.verify_env_allowlist == ("NO_PROXY", "npm_config_prefer_offline")
    assert git_sb.verify_proxy_url == "http://127.0.0.1:10808"
    assert git_sb.verify_cache_dir == cache_dir
    assert git_sb.verify_transient_retries == 1
    assert git_sb.verify_total_budget_sec == 240

    # Both sandboxes forward the same validated verify env while isolating HOME & Git configs
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("npm_config_prefer_offline", "true")
    monkeypatch.setenv("GH_TOKEN", "ghp_must_not_leak")
    host_home = str(Path.home())

    wt, _ = git_sb.prepare_worktree("FIX-401", "fc/FIX-401-dual", "main")
    probe_cmd = (
        "python3 -c 'import json, os; "
        'keys = ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", '
        '"npm_config_cache", "npm_config_prefer_offline", "HOME", "XDG_CONFIG_HOME", '
        '"GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GH_TOKEN"]; '
        "print(json.dumps({k: os.environ.get(k) for k in keys}))'"
    )
    git_res = git_sb.run_verify(wt, probe_cmd)
    orca_res = orca_sb.run_verify(wt, probe_cmd)
    assert git_res.succeeded is True
    assert orca_res.succeeded is True

    git_env = json.loads(git_res.stdout)
    orca_env = json.loads(orca_res.stdout)
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "NO_PROXY",
        "npm_config_cache",
        "npm_config_prefer_offline",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_NOSYSTEM",
        "GH_TOKEN",
    ):
        assert git_env[key] == orca_env[key]
    assert git_env["HTTP_PROXY"] == "http://127.0.0.1:10808"
    assert git_env["npm_config_cache"] == cache_dir
    assert git_env["NO_PROXY"] == "localhost,127.0.0.1"
    assert git_env["npm_config_prefer_offline"] == "true"
    assert git_env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert git_env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert git_env["GH_TOKEN"] is None
    assert git_env["HOME"] != host_home
    assert orca_env["HOME"] != host_home
    assert git_env["XDG_CONFIG_HOME"].startswith(git_env["HOME"])
    assert orca_env["XDG_CONFIG_HOME"].startswith(orca_env["HOME"])

    # Protocol signature of WorkspaceSandbox.run_verify remains unchanged
    sig = inspect.signature(WorkspaceSandbox.run_verify)
    assert list(sig.parameters) == ["self", "worktree_path", "verify_cmd", "stop_event"]
