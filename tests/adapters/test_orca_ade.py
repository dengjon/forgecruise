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
    OrcaCancellationUnconfirmedError,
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
    CodingRequest,
    FindingSeverity,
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
from forgecruise.workspace import BoundedSubprocessResult, GitWorktreeSandbox, WorkspaceError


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

    # 5. cleanup_worktree uses explicit id:<ref>, non-forced rm, and never current/active
    sandbox.cleanup_worktree(wt_path)
    assert not wt_path.exists()
    rm_cmds = [cmd for cmd in recorded_cmds if cmd[1:3] == ["worktree", "rm"]]
    assert len(rm_cmds) == 1
    assert f"id:repo-1::{wt_path}" in rm_cmds[0]
    assert "--force" not in rm_cmds[0]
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
    send_wait_status: str | None = None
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
            sess_id = (
                "orca_session_id:code-2"
                if send_wait_status == "refused"
                else "orca_session_id:code-1"
            )
            req_id = "req-code-2" if send_wait_status == "refused" else "req-code-1"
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
            if send_wait_status == "refused":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"ok": True, "result": {"requestId": "req-refused"}}),
                    stderr="",
                )
            if send_wait_status == "fenced":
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
            if req_id == "req-refused":
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout=json.dumps({"ok": False, "result": {"status": "refused"}}),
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

    # 3. Refused session falls back cleanly to a fresh `agent launch`;
    #    post-acceptance `fenced` fails closed without fallback launch
    calls.clear()
    send_wait_status = "refused"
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

    calls.clear()
    send_wait_status = "fenced"
    with pytest.raises(OrcaCancellationUnconfirmedError) as fenced_exc:
        runner.run_coding(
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
    assert fenced_exc.value.preserve_worktree is True
    assert [c[1:3] for c in calls] == [
        ["agent", "read"],
        ["agent", "send"],
        ["agent", "wait"],
    ]
    send_wait_status = None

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
        if sub == ["worktree", "list"]:
            items = [
                {
                    "id": wt_id,
                    "path": str(wt_dir),
                    "branch": f"refs/heads/{_git(wt_dir, 'symbolic-ref', '--short', '-q', 'HEAD')}",
                }
                for wt_id, wt_dir in created_paths.items()
            ]
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"ok": True, "result": {"worktrees": items}}), stderr=""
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
            if request.round_num == 0:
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
            assert request.review_mode == ReviewMode.DISCOVERY
            assert request.scoped_followup is True
            (finding,) = request.prior_findings
            return ReviewResult(
                summary="Version corrected; all clean.",
                resolved_finding_ids=[finding.id],
                completion_status=ReviewCompletionStatus.COMPLETE,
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
        assert [
            (req.round_num, req.review_mode, req.scoped_followup) for req in primary_reviews
        ] == [
            (0, ReviewMode.DISCOVERY, False),
            (1, ReviewMode.DISCOVERY, True),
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
        verify_timeout_sec=600,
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
        "verify_timeout_sec",
        "verify_env_allowlist",
        "verify_proxy_url",
        "verify_cache_dir",
        "verify_transient_retries",
        "verify_total_budget_sec",
    ):
        assert getattr(git_sb, attr) == getattr(orca_sb, attr)
    assert git_sb.verify_timeout_sec == 600
    assert orca_sb.verify_timeout_sec == 600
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


def test_orca_worktree_branch_normalization_ownership_and_ambiguity_guards(
    temp_repo: Path, tmp_path: Path
) -> None:
    """Verify refs/heads/ normalization, repo/host/path/ownership checks, and ambiguity guards."""
    orca_wt_root = tmp_path / "orca-wt"
    orca_wt_root.mkdir()
    owned_wt = orca_wt_root / "calm-otter"
    _git(temp_repo, "worktree", "add", "-b", "fc/FIX-010-hardening", str(owned_wt), "main")

    # 1. Nested git.branch with refs/heads/ prefix reuses verified ForgeCruise-owned worktree
    #    on a fresh sandbox instance (empty _worktree_refs), ignoring worktrees from other repos.
    list_items: list[dict[str, Any]] = [
        {
            "id": f"repo-other::{tmp_path / 'other'}",
            "repoId": "repo-other",
            "path": str(tmp_path / "other"),
            "branch": "refs/heads/fc/FIX-010-hardening",
            "hostId": "local",
            "name": "other-repo-wt",
        },
        {
            "id": f"repo-1::{owned_wt}",
            "repoId": "repo-1",
            "path": str(owned_wt),
            "name": "FIX-010",
            "hostId": "local",
            "git": {"branch": "refs/heads/fc/FIX-010-hardening"},
        },
    ]

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        sub = argv[1:3]
        if sub == ["repo", "list"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {"repos": [{"id": "repo-1", "path": str(temp_repo.resolve())}]},
                    }
                ),
                stderr="",
            )
        if sub == ["worktree", "list"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"worktrees": list_items}}),
                stderr="",
            )
        raise AssertionError(f"Unexpected Orca command: {argv}")

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=fake_orca,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=0,
    )
    sandbox = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=client)
    wt_path, _base_sha = sandbox.prepare_worktree("FIX-010", "fc/FIX-010-hardening", "main")
    assert wt_path.resolve() == owned_wt.resolve()

    _git(owned_wt, "checkout", "-b", "other-work")
    notes = owned_wt / "untracked.txt"
    notes.write_text("keep")
    with pytest.raises(WorkspaceError, match="other-work"):
        sandbox.prepare_worktree("FIX-010", "fc/FIX-010-hardening", "main")
    assert notes.read_text() == "keep"
    assert _git(owned_wt, "branch", "--show-current") == "other-work"
    _git(owned_wt, "checkout", "fc/FIX-010-hardening")

    # 2. Non-local hostId rejected on fresh sandbox
    sandbox_remote = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=client)
    list_items = [
        {
            "id": f"repo-1::{owned_wt}",
            "repoId": "repo-1",
            "path": str(owned_wt),
            "name": "FIX-010",
            "hostId": "paired-remote-host",
            "branch": "refs/heads/fc/FIX-010-hardening",
        }
    ]
    with pytest.raises(WorkspaceError, match="local execution host"):
        sandbox_remote.prepare_worktree("FIX-010", "fc/FIX-010-hardening", "main")

    # 3. Non-linked directory rejected (not in `git worktree list --porcelain`)
    fake_dir = tmp_path / "not-a-git-worktree"
    fake_dir.mkdir()
    sandbox_unlinked = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=client)
    list_items = [
        {
            "id": f"repo-1::{fake_dir}",
            "repoId": "repo-1",
            "path": str(fake_dir),
            "name": "FIX-010",
            "hostId": "local",
            "branch": "refs/heads/fc/FIX-010-hardening",
        }
    ]
    with pytest.raises(WorkspaceError, match="linked Git worktree"):
        sandbox_unlinked.prepare_worktree("FIX-010", "fc/FIX-010-hardening", "main")

    # 4. Unverified developer worktree holding the branch is rejected without resetting/detaching
    dev_wt = tmp_path / "dev-manual"
    _git(temp_repo, "worktree", "add", "-b", "fc/FIX-011-dev", str(dev_wt), "main")
    (dev_wt / "app" / "wip.py").write_text("KEEP_ME = True\n", encoding="utf-8")
    sandbox_dev = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=client)
    list_items = [
        {
            "id": f"repo-1::{dev_wt}",
            "repoId": "repo-1",
            "path": str(dev_wt),
            "name": "dev-manual",
            "hostId": "local",
            "branch": "refs/heads/fc/FIX-011-dev",
        }
    ]
    with pytest.raises(WorkspaceError, match="not verified as ForgeCruise-owned"):
        sandbox_dev.prepare_worktree("FIX-011", "fc/FIX-011-dev", "main")
    assert _git(dev_wt, "symbolic-ref", "--short", "HEAD") == "fc/FIX-011-dev"
    assert (dev_wt / "app" / "wip.py").read_text(encoding="utf-8") == "KEEP_ME = True\n"

    # 5. Unverified non-Orca Git worktree holding the branch fails closed BEFORE worktree_create
    list_items = []
    with pytest.raises(WorkspaceError, match="unverified worktree"):
        sandbox_dev.prepare_worktree("FIX-011", "fc/FIX-011-dev", "main")
    assert _git(dev_wt, "symbolic-ref", "--short", "HEAD") == "fc/FIX-011-dev"

    # 6. Ambiguous/multiple Orca worktree matches fail closed
    owned_wt2 = orca_wt_root / "FIX-010-extra"
    _git(temp_repo, "worktree", "add", "--detach", str(owned_wt2), "main")
    sandbox_ambig = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=client)
    list_items = [
        {
            "id": f"repo-1::{owned_wt}",
            "repoId": "repo-1",
            "path": str(owned_wt),
            "name": "FIX-010",
            "branch": "refs/heads/fc/FIX-010-hardening",
        },
        {
            "id": f"repo-1::{owned_wt2}",
            "repoId": "repo-1",
            "path": str(owned_wt2),
            "name": "FIX-010-2",
            "branch": "refs/heads/fc/FIX-010-hardening",
        },
    ]
    with pytest.raises(WorkspaceError, match="Ambiguous Orca worktree match"):
        sandbox_ambig.prepare_worktree("FIX-010", "fc/FIX-010-hardening", "main")


def test_orca_worktree_list_truncated_and_host_scope_fail_closed(temp_repo: Path) -> None:
    """Truncated or host-incomplete `worktree list` fails closed instead of assuming absence."""
    seen_list_cmds: list[list[str]] = []
    list_response: dict[str, Any] = {}

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        sub = argv[1:3]
        if sub == ["repo", "list"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {"repos": [{"id": "repo-1", "path": str(temp_repo.resolve())}]},
                    }
                ),
                stderr="",
            )
        if sub == ["worktree", "list"]:
            seen_list_cmds.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(list_response), stderr="")
        raise AssertionError(f"Unexpected Orca command: {argv}")

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=fake_orca,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=0,
    )
    sandbox = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=client)

    list_response = {"ok": True, "result": {"worktrees": [], "truncated": True}}
    with pytest.raises(WorkspaceError, match="truncated=true"):
        sandbox.prepare_worktree("FIX-010", "fc/FIX-010-trunc", "main")
    assert "--limit" in seen_list_cmds[-1]

    list_response = {"ok": True, "result": {"worktrees": [], "hostScope": "remote"}}
    with pytest.raises(WorkspaceError, match="hostScope"):
        sandbox.prepare_worktree("FIX-010", "fc/FIX-010-scope", "main")

    list_response = {
        "ok": True,
        "result": {"worktrees": [], "hostScope": {"includesLocal": False, "hosts": ["remote-1"]}},
    }
    with pytest.raises(WorkspaceError, match="hostScope"):
        sandbox.prepare_worktree("FIX-010", "fc/FIX-010-scope2", "main")

    # Live Orca 1.4.320 hostScope schema (`hostIds`, `omittedHostIds`, `omittedHostSelectors`)
    list_response = {
        "ok": True,
        "result": {
            "worktrees": [],
            "hostScope": {
                "hostIds": ["runtime:remote-1"],
                "omittedHostIds": ["local"],
                "omittedHostSelectors": [
                    {"hostId": "local", "selector": "--environment local"},
                ],
            },
            "truncated": False,
        },
    }
    with pytest.raises(WorkspaceError, match="omittedHostIds"):
        sandbox.prepare_worktree("FIX-010", "fc/FIX-010-scope3", "main")

    list_response = {
        "ok": True,
        "result": {
            "worktrees": [],
            "hostScope": {
                "hostIds": ["runtime:remote-1"],
            },
            "truncated": False,
        },
    }
    with pytest.raises(WorkspaceError, match="hostIds"):
        sandbox.prepare_worktree("FIX-010", "fc/FIX-010-scope4", "main")


def test_orca_14_live_worktree_display_name_identity_host_and_limited_unconfirmed_guard(
    temp_repo: Path, tmp_path: Path
) -> None:
    """Verify live Orca 1.4.320 `displayName`, `identity.executionHostId`, and limited read."""
    from forgecruise.ade.orca import _extract_agent_read_text

    orca_wt_root = tmp_path / "orca-live-wt"
    orca_wt_root.mkdir()
    owned_wt = orca_wt_root / "swift-otter"
    _git(temp_repo, "worktree", "add", "-b", "fc/FIX-015-live", str(owned_wt), "main")

    list_items: list[dict[str, Any]] = []

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        sub = argv[1:3]
        if sub == ["repo", "list"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {"repos": [{"id": "repo-1", "path": str(temp_repo.resolve())}]},
                    }
                ),
                stderr="",
            )
        if sub == ["worktree", "list"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "worktrees": list_items,
                            "hostScope": {
                                "hostIds": ["local"],
                                "omittedHostIds": ["runtime:paired-1"],
                            },
                            "truncated": False,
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
        max_retries=0,
    )

    # 1. `displayName` matches spec token while `hostIds` includes `local` -> verified reuse
    list_items = [
        {
            "id": f"repo-1::{owned_wt}",
            "repoId": "repo-1",
            "hostId": "local",
            "identity": {"executionHostId": "local"},
            "path": str(owned_wt),
            "branch": "refs/heads/fc/FIX-015-live",
            "displayName": "FIX-015",
            "isMainWorktree": False,
        }
    ]
    sandbox = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=client)
    wt_path, _ = sandbox.prepare_worktree("FIX-015", "fc/FIX-015-live", "main")
    assert wt_path.resolve() == owned_wt.resolve()

    # 2. Non-local `identity.executionHostId` fails closed even if `hostId` is omitted
    list_items = [
        {
            "id": f"repo-1::{owned_wt}",
            "repoId": "repo-1",
            "identity": {"executionHostId": "runtime:remote-1"},
            "path": str(owned_wt),
            "branch": "refs/heads/fc/FIX-015-live",
            "displayName": "FIX-015",
        }
    ]
    sandbox2 = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=client)
    with pytest.raises(WorkspaceError, match="local execution host"):
        sandbox2.prepare_worktree("FIX-015", "fc/FIX-015-live", "main")

    # 3. `isMainWorktree: true` fails closed even if path differs from repo_root
    list_items = [
        {
            "id": f"repo-1::{owned_wt}",
            "repoId": "repo-1",
            "hostId": "local",
            "path": str(owned_wt),
            "branch": "refs/heads/fc/FIX-015-live",
            "displayName": "FIX-015",
            "isMainWorktree": True,
        }
    ]
    sandbox3 = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=client)
    with pytest.raises(WorkspaceError, match="primary checkout"):
        sandbox3.prepare_worktree("FIX-015", "fc/FIX-015-live", "main")

    # 4. Limited transcript on an unconfirmed turn with prior entries must NOT leak repeated prompt
    repeated_payload = {
        "ok": True,
        "result": {
            "limited": True,
            "entries": [
                {"role": "user", "text": "Fix the bug"},
                {"role": "assistant", "text": "Stale reply from earlier turn"},
            ],
        },
    }
    assert (
        _extract_agent_read_text(
            repeated_payload,
            prior_entry_count=20,
            turn_confirmed=False,
            prompt_text="Fix the bug",
        )
        == ""
    )
    assert (
        _extract_agent_read_text(
            repeated_payload,
            prior_entry_count=20,
            turn_confirmed=True,
            prompt_text="Fix the bug",
        )
        == "Stale reply from earlier turn"
    )


def test_orca_worktree_create_branch_flag_and_older_cli_fallback(
    temp_repo: Path, tmp_path: Path
) -> None:
    """`prepare_worktree` passes `--branch` only for new refs, falling back if CLI rejects it."""
    orca_wt_root = tmp_path / "orca-wt"
    orca_wt_root.mkdir()
    create_cmds: list[list[str]] = []
    reject_branch_flag = False
    counter = [0]

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        sub = argv[1:3]
        if sub == ["repo", "list"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {"repos": [{"id": "repo-1", "path": str(temp_repo.resolve())}]},
                    }
                ),
                stderr="",
            )
        if sub == ["worktree", "list"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"ok": True, "result": {"worktrees": []}}), stderr=""
            )
        if sub == ["worktree", "create"]:
            create_cmds.append(list(argv))
            if reject_branch_flag and "--branch" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    2,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error": {
                                "code": "unknown_option",
                                "message": "Unknown option: --branch",
                            },
                        }
                    ),
                    stderr="",
                )
            counter[0] += 1
            wt_dir = orca_wt_root / f"wt-{counter[0]}"
            if "--branch" in argv:
                br = argv[argv.index("--branch") + 1]
                _git(temp_repo, "worktree", "add", "-b", br, str(wt_dir), "main")
            else:
                _git(temp_repo, "worktree", "add", "--detach", str(wt_dir), "main")
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {"worktree": {"id": f"repo-1::{wt_dir}", "path": str(wt_dir)}},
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
        max_retries=0,
    )
    sandbox = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=client)

    # 1. Brand-new branch passes --branch <branch_name>
    wt1, _ = sandbox.prepare_worktree("FIX-020", "fc/FIX-020-new", "main")
    assert wt1.is_dir()
    assert "--branch" in create_cmds[-1]
    assert create_cmds[-1][create_cmds[-1].index("--branch") + 1] == "fc/FIX-020-new"

    # 2. Pre-existing local branch does NOT pass --branch
    _git(temp_repo, "branch", "fc/FIX-021-existing", "main")
    wt2, _ = sandbox.prepare_worktree("FIX-021", "fc/FIX-021-existing", "main")
    assert wt2.is_dir()
    assert "--branch" not in create_cmds[-1]
    assert _git(wt2, "symbolic-ref", "--short", "HEAD") == "fc/FIX-021-existing"

    # 3. Older CLI rejecting --branch falls back cleanly without --branch
    reject_branch_flag = True
    create_cmds.clear()
    wt3, _ = sandbox.prepare_worktree("FIX-022", "fc/FIX-022-legacy", "main")
    assert wt3.is_dir()
    assert len(create_cmds) == 2
    assert "--branch" in create_cmds[0]
    assert "--branch" not in create_cmds[1]
    assert _git(wt3, "symbolic-ref", "--short", "HEAD") == "fc/FIX-022-legacy"


def test_orca_cleanup_worktree_show_and_fail_closed_preservation(
    temp_repo: Path, tmp_path: Path
) -> None:
    """`cleanup_worktree` uses `worktree show`, fails closed on errors, and avoids `rmtree`."""
    wt_dir = tmp_path / "orca-wt" / "FIX-030"
    wt_dir.parent.mkdir()
    _git(temp_repo, "worktree", "add", "-b", "fc/FIX-030-cleanup", str(wt_dir), "main")

    show_mode = "runtime_error"
    rm_mode = "refused"
    seen_cmds: list[list[str]] = []

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(argv))
        sub = argv[1:3]
        if sub == ["worktree", "show"]:
            if show_mode == "runtime_error":
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout=json.dumps(
                        {"ok": False, "error": {"code": "runtime_unavailable", "message": "down"}}
                    ),
                    stderr="",
                )
            if show_mode == "found":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "worktree": {"id": f"repo-1::{wt_dir}", "path": str(wt_dir)}
                            },
                        }
                    ),
                    stderr="",
                )
            if show_mode == "not_found":
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error": {"code": "selector_not_found", "message": "not found"},
                        }
                    ),
                    stderr="",
                )
            if show_mode == "unsupported":
                return subprocess.CompletedProcess(
                    argv,
                    2,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error": {
                                "code": "unknown_command",
                                "message": "Unknown command: worktree show",
                            },
                        }
                    ),
                    stderr="",
                )
        if sub == ["repo", "list"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {"repos": [{"id": "repo-1", "path": str(temp_repo.resolve())}]},
                    }
                ),
                stderr="",
            )
        if sub == ["worktree", "list"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"ok": True, "result": {"worktrees": [], "truncated": True}}),
                stderr="",
            )
        if sub == ["worktree", "rm"]:
            assert "--force" not in argv
            if rm_mode == "refused":
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error": {"code": "session_active", "message": "active agent session"},
                        }
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"ok": True, "result": {"removed": True}}), stderr=""
            )
        raise AssertionError(f"Unexpected Orca command: {argv}")

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=fake_orca,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=0,
    )
    sandbox = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=client)

    # 1. Lookup runtime error -> raises WorkspaceError and preserves worktree on disk
    with pytest.raises(WorkspaceError, match="Failed to look up Orca worktree"):
        sandbox.cleanup_worktree(wt_dir)
    assert wt_dir.is_dir()

    # 2. Older CLI without `worktree show` falls back to `worktree list`; truncated fails closed
    show_mode = "unsupported"
    with pytest.raises(WorkspaceError, match="truncated=true"):
        sandbox.cleanup_worktree(wt_dir)
    assert wt_dir.is_dir()

    # 3. `worktree show` finds worktree, then non-forced `worktree rm` refuses -> preserves worktree
    show_mode = "found"
    rm_mode = "refused"
    with pytest.raises(WorkspaceError, match="preserving worktree safely"):
        sandbox.cleanup_worktree(wt_dir)
    assert wt_dir.is_dir()

    # 4. Confirmed unregistered (`selector_not_found`) safely invokes Git cleanup
    sandbox_fresh = OrcaWorktreeSandbox(temp_repo, protected_paths=["tests/"], client=client)
    show_mode = "not_found"
    sandbox_fresh.cleanup_worktree(wt_dir)
    assert not wt_dir.exists()


def test_orca_cli_readonly_only_retry_discipline() -> None:
    """Automatic `runtime_unavailable` retry applies strictly to read-only Orca subcommands."""
    calls: list[list[str]] = []
    sleeps: list[float] = []

    def always_unavailable(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout=json.dumps(
                {"ok": False, "error": {"code": "runtime_unavailable", "message": "busy"}}
            ),
            stderr="",
        )

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=always_unavailable,
        sleep_fn=sleeps.append,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=2,
        retry_delay_sec=0.1,
    )

    readonly_invocations = [
        lambda: client.status(),
        lambda: client.repo_list(),
        lambda: client.worktree_list(repo_selector="id:repo-1"),
        lambda: client.worktree_show("path:/tmp/wt"),
        lambda: client.agent_read("orca_session_id:s1"),
        lambda: client.agent_show("orca_session_id:s1"),
        lambda: client.agent_installed(),
    ]
    for fn in readonly_invocations:
        calls.clear()
        sleeps.clear()
        with pytest.raises(OrcaCLIError):
            fn()
        assert len(calls) == 3, f"Expected 3 attempts for read-only command, got {calls}"
        assert sleeps == [0.1, 0.1]

    # `agent wait` is also read-only and retries on `runtime_unavailable` (exit 1 is in ok_codes)
    calls.clear()
    sleeps.clear()
    wait_code, _wait_payload = client.agent_wait("req-1", timeout_sec=5)
    assert wait_code == 1
    assert len(calls) == 3
    assert sleeps == [0.1, 0.1]

    mutating_invocations = [
        lambda: client.repo_add(Path("/tmp/repo")),
        lambda: client.worktree_create(repo_selector="id:repo-1", name="FIX-1", base_branch="main"),
        lambda: client.worktree_rm("id:repo-1::/tmp/wt"),
        lambda: client.worktree_set("id:repo-1::/tmp/wt", workspace_status="in-progress"),
        lambda: client.reference_add("id:repo-1::/tmp/wt", "https://example.com/pr/1"),
        lambda: client.agent_launch(
            agent="codex", worktree_selector="id:repo-1::/tmp/wt", prompt="hi"
        ),
        lambda: client.agent_send("orca_session_id:s1", "follow-up"),
    ]
    for fn in mutating_invocations:
        calls.clear()
        sleeps.clear()
        with pytest.raises(OrcaCLIError):
            fn()
        assert len(calls) == 1, f"Mutating command MUST NOT retry: {calls}"
        assert sleeps == []


def test_orca_session_identity_launch_prompt_and_effort_model_guards(tmp_path: Path) -> None:
    """Reject term handles, chat->terminal fallback, prompt errors, and effort without model."""
    calls: list[list[str]] = []
    launch_payload: dict[str, Any] = {}
    close_stdout: str = json.dumps({"ok": True, "result": {"close": {"ptyKilled": True}}})

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        sub = argv[1:3]
        if sub == ["agent", "launch"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(launch_payload), stderr=""
            )
        if sub == ["terminal", "close"]:
            return subprocess.CompletedProcess(argv, 0, stdout=close_stdout, stderr="")
        raise AssertionError(f"Unexpected Orca command: {argv}")

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=fake_orca,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=0,
    )

    # 1. Terminal handles are rejected immediately before invoking CLI
    for fn in (
        lambda: client.agent_read("term_abc123"),
        lambda: client.agent_send("term_abc123", "hello"),
        lambda: client.agent_show("term_abc123"),
    ):
        with pytest.raises(OrcaCLIError, match="terminal handle"):
            fn()
    assert calls == []

    # 2. `--effort` without `--model` fails closed on both client and runner without CLI calls
    with pytest.raises(RunnerExecutionError, match="coding_effort: null"):
        client.agent_launch(
            agent="codex",
            worktree_selector="id:repo-1::/tmp/wt",
            prompt="hello",
            model=None,
            effort="high",
        )
    runner_bad_effort = OrcaAgentRunner(
        orca_config=OrcaConfig(coding_agent="codex"),
        model=None,
        effort=ReasoningEffort.HIGH,
        client=client,
    )
    with pytest.raises(RunnerExecutionError, match="coding_model"):
        runner_bad_effort.run_coding(
            CodingRequest(
                run_id="run-effort",
                spec=_sample_spec(),
                worktree_path=tmp_path,
                base_sha="a" * 40,
            ),
            [],
        )
    assert calls == []

    # 3. Runner refuses resuming a `term_...` session_ref
    runner = OrcaAgentRunner(orca_config=OrcaConfig(surface="chat"), client=client)
    with pytest.raises(RunnerExecutionError, match="terminal handle"):
        runner.run_coding(
            CodingRequest(
                run_id="run-term",
                spec=_sample_spec(),
                worktree_path=tmp_path,
                base_sha="a" * 40,
                session_ref="term_999",
            ),
            [],
        )
    assert calls == []

    # 4. `surface: chat` rejects `launch.outcome.kind == "terminal"` fallback:
    #    confirmed ptyKilled=True -> RunnerExecutionError; empty `{}` -> unconfirmed
    calls.clear()
    launch_payload = {
        "ok": True,
        "result": {
            "launch": {
                "outcome": {"kind": "terminal", "handle": "term_fallback_1"},
                "prompt": {"requestId": "req-term"},
            }
        },
    }
    close_stdout = json.dumps({"ok": True, "result": {"close": {"ptyKilled": True}}})
    with pytest.raises(RunnerExecutionError, match="outcome.kind == 'terminal'") as fb_exc:
        runner.run_coding(
            CodingRequest(
                run_id="run-term-fb",
                spec=_sample_spec(),
                worktree_path=tmp_path,
                base_sha="a" * 40,
            ),
            [],
        )
    assert not isinstance(fb_exc.value, OrcaCancellationUnconfirmedError)
    assert [c[1:3] for c in calls] == [["agent", "launch"], ["terminal", "close"]]
    assert "term_fallback_1" in calls[1]

    calls.clear()
    close_stdout = ""
    with pytest.raises(OrcaCancellationUnconfirmedError) as fb_unconfirmed:
        runner.run_coding(
            CodingRequest(
                run_id="run-term-fb-empty",
                spec=_sample_spec(),
                worktree_path=tmp_path,
                base_sha="a" * 40,
            ),
            [],
        )
    assert fb_unconfirmed.value.preserve_worktree is True

    # 5. Terminal-only handle without `outcome.kind == "terminal"` closes terminal before raising
    calls.clear()
    close_stdout = json.dumps({"ok": True, "result": {"close": {"ptyKilled": True}}})
    launch_payload = {
        "ok": True,
        "result": {
            "agentTerminalHandle": "term_only_handle",
            "launch": {"outcome": {"kind": "structured", "handle": "term_only_handle"}},
        },
    }
    with pytest.raises(RunnerExecutionError, match="valid Orca session ID") as term_only_exc:
        runner.run_coding(
            CodingRequest(
                run_id="run-term-only",
                spec=_sample_spec(),
                worktree_path=tmp_path,
                base_sha="a" * 40,
            ),
            [],
        )
    assert not isinstance(term_only_exc.value, OrcaCancellationUnconfirmedError)
    assert [c[1:3] for c in calls] == [["agent", "launch"], ["terminal", "close"]]
    assert "term_only_handle" in calls[1]

    # 6. `launch.prompt` delivery error AFTER chat session creation preserves worktree fail-closed
    calls.clear()
    launch_payload = {
        "ok": True,
        "result": {
            "launch": {
                "outcome": {"kind": "structured", "handle": "orca_session_id:ok-1"},
                "prompt": {"status": "refused", "error": "session busy"},
            }
        },
    }
    with pytest.raises(OrcaCancellationUnconfirmedError, match="prompt") as prompt_exc:
        runner.run_coding(
            CodingRequest(
                run_id="run-prompt-err",
                spec=_sample_spec(),
                worktree_path=tmp_path,
                base_sha="a" * 40,
            ),
            [],
        )
    assert prompt_exc.value.preserve_worktree is True


def test_orca_14323_top_level_outcome_polling_terminal_close_and_orphan_safety(
    tmp_path: Path,
) -> None:
    """Verify Orca 1.4.323 top-level outcome parsing, polling safety, terminal close, and guards."""
    calls: list[list[str]] = []
    mode = "live_14323"
    read_step = 0
    now = [0.0]

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal read_step
        calls.append(list(argv))
        sub = argv[1:3]

        if sub == ["agent", "wait"]:
            raise AssertionError(f"messageId must NEVER be passed to agent wait: {argv}")

        if sub == ["agent", "launch"]:
            if mode == "live_14323":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "outcome": {
                                    "kind": "structured",
                                    "handle": "orca_session_id:live-14323",
                                },
                                "receipt": {"mode": "structured"},
                                "prompt": {
                                    "delivery": "submit",
                                    "outcome": "journaled",
                                    "messageId": "msg-not-a-request-id",
                                },
                            },
                        }
                    ),
                    stderr="",
                )
            if mode == "receipt_mode_structured":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "outcome": {"handle": "orca_session_id:from-receipt"},
                                "receipt": {"mode": "structured"},
                                "prompt": {"delivery": "submit", "outcome": "journaled"},
                            },
                        }
                    ),
                    stderr="",
                )
            if mode in {"top_term_ok", "top_term_empty", "top_term_false", "top_term_err"}:
                # Bad prompt proves terminal handle classification runs BEFORE prompt validation
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "outcome": {"kind": "terminal", "handle": "term_live_99"},
                                "receipt": {"mode": "terminal"},
                                "prompt": {"outcome": "failed", "error": "prompt rejected"},
                            },
                        }
                    ),
                    stderr="",
                )
            if mode == "term_missing_handle":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "outcome": {"kind": "terminal"},
                                "receipt": {"mode": "terminal"},
                            },
                        }
                    ),
                    stderr="",
                )
            if mode in {"cli_err_term_ok", "cli_err_term_unconfirmed"}:
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error": {"code": "launch_partial", "message": "prompt timed out"},
                            "result": {
                                "outcome": {"kind": "terminal", "handle": "term_err_42"},
                            },
                        }
                    ),
                    stderr="",
                )
            if mode == "cli_err_chat":
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error": {"code": "prompt_error", "message": "failed after create"},
                            "result": {
                                "outcome": {
                                    "kind": "structured",
                                    "handle": "orca_session_id:err-chat-1",
                                }
                            },
                        }
                    ),
                    stderr="",
                )
            if mode == "cli_err_timeout":
                raise subprocess.TimeoutExpired(argv, timeout=120)
            if mode == "cli_err_operation_id":
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error": {
                                "code": "ipc_lost",
                                "message": "lost reply",
                                "operationId": "op-lost-7",
                            },
                        }
                    ),
                    stderr="",
                )
            if mode == "prompt_fail_after_chat":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "outcome": {
                                    "kind": "structured",
                                    "handle": "orca_session_id:live-chat-prompt-fail",
                                },
                                "prompt": {"delivery": "submit", "outcome": "failed"},
                            },
                        }
                    ),
                    stderr="",
                )
            if mode == "lost_empty_reply":
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            if mode in {"mid_poll_read_fail", "poll_deadline_unsupported_cancel"}:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "outcome": {
                                    "kind": "structured",
                                    "handle": "orca_session_id:poll-guard-1",
                                },
                                "prompt": {
                                    "delivery": "submit",
                                    "outcome": "journaled",
                                    "messageId": "msg-poll",
                                },
                            },
                        }
                    ),
                    stderr="",
                )

        if sub == ["terminal", "close"]:
            if mode in {"top_term_ok", "cli_err_term_ok"}:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"ok": True, "result": {"close": {"ptyKilled": True}}}),
                    stderr="",
                )
            if mode in {"top_term_empty", "cli_err_term_unconfirmed"}:
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            if mode == "top_term_false":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"ok": True, "result": {"close": {"ptyKilled": False}}}),
                    stderr="",
                )
            if mode == "top_term_err":
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout=json.dumps(
                        {"ok": False, "error": {"code": "not_killed", "message": "still alive"}}
                    ),
                    stderr="",
                )

        if sub == ["agent", "read"]:
            read_step += 1
            if mode == "receipt_mode_structured":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "state": "idle",
                                "entries": [{"role": "assistant", "text": "Receipt mode ok"}],
                            },
                        }
                    ),
                    stderr="",
                )
            if mode == "mid_poll_read_fail":
                if read_step == 1:
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout=json.dumps(
                            {"ok": True, "result": {"state": "working", "entries": []}}
                        ),
                        stderr="",
                    )
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout=json.dumps(
                        {"ok": False, "error": {"code": "ipc_error", "message": "socket closed"}}
                    ),
                    stderr="",
                )
            if mode == "poll_deadline_unsupported_cancel":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {"ok": True, "result": {"state": "unknown_in_flight", "entries": []}}
                    ),
                    stderr="",
                )
            # Live Orca 1.4.323 read sequence: working+tool -> missing state -> unknown -> idle
            if read_step == 1:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "state": "working",
                                "limited": True,
                                "entries": [
                                    {"kind": "message", "role": "user", "text": "task prompt"},
                                    {"kind": "tool", "name": "edit_file", "text": "tool trace"},
                                ],
                            },
                        }
                    ),
                    stderr="",
                )
            if read_step == 2:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "limited": True,
                                "entries": [
                                    {"kind": "tool", "name": "run_command", "text": "pytest"},
                                ],
                            },
                        }
                    ),
                    stderr="",
                )
            if read_step == 3:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "state": "streaming_tools",
                                "limited": True,
                                "entries": [],
                            },
                        }
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "state": "idle",
                            "limited": True,
                            "entries": [
                                {"kind": "tool", "name": "edit_file", "text": "tool noise"},
                                {
                                    "kind": "message",
                                    "role": "assistant",
                                    "text": "Completed FIX-025 cleanly.",
                                },
                            ],
                        },
                    }
                ),
                stderr="",
            )

        if sub == ["agent", "show"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "places": [{"state": "working", "mainAgentState": "working"}],
                        },
                    }
                ),
                stderr="",
            )

        if sub == ["agent", "cancel"]:
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="Unknown command: agent cancel"
            )

        raise AssertionError(f"Unexpected Orca command: {argv}")

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=fake_orca,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=0,
    )

    # 0. Defensive `surface: terminal` guard on OrcaAgentRunner.__init__ and run_coding
    with pytest.raises(ConfigError, match="orca.surface: chat"):
        OrcaAgentRunner(orca_config=OrcaConfig(surface="terminal"), client=client)
    assert calls == []

    # Non-terminal handle refused by client.terminal_close without invoking CLI
    ok_non_term, detail_non_term = client.terminal_close("orca_session_id:not-terminal")
    assert ok_non_term is False
    assert "non-terminal" in detail_non_term
    assert calls == []

    runner = OrcaAgentRunner(
        orca_config=OrcaConfig(surface="chat", poll_interval_sec=1.0),
        client=client,
        monotonic_fn=lambda: now[0],
        sleep_fn=lambda s: now.__setitem__(0, now[0] + max(s, 1.0)),
    )

    req = CodingRequest(
        run_id="run-14323",
        spec=_sample_spec(),
        worktree_path=tmp_path,
        base_sha="a" * 40,
    )

    # 1. Orca 1.4.323 top-level outcome + journaled messageId polls past working/unknown to idle
    res = runner.run_coding(req, [])
    assert res.session_ref == "orca_session_id:live-14323"
    assert res.output_log == "Completed FIX-025 cleanly."
    assert "tool noise" not in res.output_log
    assert [c[1:3] for c in calls] == [
        ["agent", "launch"],
        ["agent", "read"],
        ["agent", "read"],
        ["agent", "show"],
        ["agent", "read"],
        ["agent", "read"],
    ]

    # 1b. Receipt mode fallback when outcome.kind is absent
    calls.clear()
    read_step = 0
    mode = "receipt_mode_structured"
    res_receipt = runner.run_coding(req, [])
    assert res_receipt.session_ref == "orca_session_id:from-receipt"
    assert res_receipt.output_log == "Receipt mode ok"

    # 2. Top-level terminal fallback runs BEFORE prompt validation:
    #    confirmed ptyKilled=True -> plain RunnerExecutionError
    calls.clear()
    mode = "top_term_ok"
    with pytest.raises(RunnerExecutionError, match="outcome.kind == 'terminal'") as exc_top_ok:
        runner.run_coding(req, [])
    assert not isinstance(exc_top_ok.value, OrcaCancellationUnconfirmedError)
    assert [c[1:3] for c in calls] == [["agent", "launch"], ["terminal", "close"]]
    assert calls[1][1:] == ["terminal", "close", "--terminal", "term_live_99", "--json"]

    # Unconfirmed closes (empty stdout, ptyKilled=False, error, missing handle) preserve worktree
    for bad_mode, expect_close_call in (
        ("top_term_empty", True),
        ("top_term_false", True),
        ("top_term_err", True),
        ("term_missing_handle", False),
    ):
        calls.clear()
        mode = bad_mode
        with pytest.raises(OrcaCancellationUnconfirmedError) as exc_bad_term:
            runner.run_coding(req, [])
        assert exc_bad_term.value.preserve_worktree is True
        expected_cmds = (
            [["agent", "launch"], ["terminal", "close"]]
            if expect_close_call
            else [["agent", "launch"]]
        )
        assert [c[1:3] for c in calls] == expected_cmds

    # 3. CLI error payload with spawned terminal handle: confirmed vs unconfirmed
    calls.clear()
    mode = "cli_err_term_ok"
    with pytest.raises(RunnerExecutionError) as err_term_ok:
        runner.run_coding(req, [])
    assert not isinstance(err_term_ok.value, OrcaCancellationUnconfirmedError)
    assert [c[1:3] for c in calls] == [["agent", "launch"], ["terminal", "close"]]
    assert "term_err_42" in calls[1]

    calls.clear()
    mode = "cli_err_term_unconfirmed"
    with pytest.raises(OrcaCancellationUnconfirmedError) as err_term_unconf:
        runner.run_coding(req, [])
    assert err_term_unconf.value.preserve_worktree is True

    # 4. Prompt failure after chat creation, CLI error with chat/timeout/opId, or empty reply
    for orphan_mode in (
        "cli_err_chat",
        "cli_err_timeout",
        "cli_err_operation_id",
        "prompt_fail_after_chat",
        "lost_empty_reply",
    ):
        calls.clear()
        mode = orphan_mode
        with pytest.raises(OrcaCancellationUnconfirmedError) as exc_orphan:
            runner.run_coding(req, [])
        assert exc_orphan.value.preserve_worktree is True
        assert sum(1 for c in calls if c[1:3] == ["agent", "launch"]) == 1

    # 5. Mid-poll agent_read failure & polling deadline with unsupported cancel -> preserve worktree
    calls.clear()
    read_step = 0
    mode = "mid_poll_read_fail"
    with pytest.raises(OrcaCancellationUnconfirmedError, match="agent read") as exc_poll_fail:
        runner.run_coding(req, [])
    assert exc_poll_fail.value.preserve_worktree is True
    assert sum(1 for c in calls if c[1:3] == ["agent", "launch"]) == 1

    calls.clear()
    read_step = 0
    now[0] = 0.0
    mode = "poll_deadline_unsupported_cancel"
    with pytest.raises(OrcaCancellationUnconfirmedError, match="cancellation") as exc_deadline:
        runner.run_coding(req.model_copy(update={"timeout_sec": 3}), [])
    assert exc_deadline.value.preserve_worktree is True
    assert any(c[1:3] == ["agent", "cancel"] for c in calls)
    assert sum(1 for c in calls if c[1:3] == ["agent", "launch"]) == 1

    # 6. Defensive guard in run_coding if orca_config mutated to terminal post-init
    calls.clear()
    runner.orca_config = OrcaConfig(surface="terminal")
    with pytest.raises(RunnerExecutionError, match="orca.surface: chat"):
        runner.run_coding(req, [])
    assert calls == []


def test_factory_verify_timeout_sec_parity_and_budget_cap_without_sleeping(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both factory sandboxes honor verify_timeout_sec=600 and cap to smaller total budget."""
    import forgecruise.workspace as ws_mod

    def _build_ctx(kind: SandboxKind, total_budget: int | None) -> WorkspaceContext:
        cfg = ProjectConfig(
            project_name="verify-timeout-parity",
            default_branch="main",
            protected_paths=["tests/"],
            sandbox=kind,
            verify_timeout_sec=600,
            verify_total_budget_sec=total_budget,
            orca=OrcaConfig(cli_bin="orca-ide"),
        )
        state_dir = tmp_path / f"state-{kind.value}-{total_budget}"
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

    orig_run_subprocess_bounded = ws_mod.run_subprocess_bounded
    observed_timeouts: list[float] = []
    mock_result: list[BoundedSubprocessResult] = [
        BoundedSubprocessResult(returncode=0, stdout="ok\n", stderr="", duration_ms=10)
    ]

    def fake_bounded(
        cmd: list[str] | tuple[str, ...],
        *,
        timeout_sec: float,
        **kwargs: Any,
    ) -> BoundedSubprocessResult:
        if cmd and cmd[0] == "/bin/sh":
            observed_timeouts.append(timeout_sec)
            return mock_result[0]
        return orig_run_subprocess_bounded(cmd, timeout_sec=timeout_sec, **kwargs)

    monkeypatch.setattr(ws_mod, "run_subprocess_bounded", fake_bounded)
    monkeypatch.setattr(ws_mod.time, "monotonic", lambda: 1000.0)

    git_capped = EngineFactory.build_sandbox(_build_ctx(SandboxKind.GIT, total_budget=240))
    orca_capped = EngineFactory.build_sandbox(_build_ctx(SandboxKind.ORCA, total_budget=240))
    wt, _ = git_capped.prepare_worktree("FIX-402", "fc/FIX-402-verify-timeout", "main")

    # 1. Capped by smaller verify_total_budget_sec=240 on both Git and Orca sandboxes
    for sb in (git_capped, orca_capped):
        assert sb.verify_timeout_sec == 600
        assert sb.verify_total_budget_sec == 240

        observed_timeouts.clear()
        mock_result[0] = BoundedSubprocessResult(
            returncode=124, stdout="", stderr="", duration_ms=5, timed_out=True
        )
        res_capped = sb.run_verify(wt, "pytest -q")
        assert observed_timeouts == [pytest.approx(240.0)]
        assert res_capped.exit_code == 124
        assert "total budget (240s)" in res_capped.stderr

    # 2. Uncapped verify_timeout_sec=600 when verify_total_budget_sec is None
    for kind in (SandboxKind.GIT, SandboxKind.ORCA):
        sb = EngineFactory.build_sandbox(_build_ctx(kind, total_budget=None))
        assert sb.verify_timeout_sec == 600
        assert sb.verify_total_budget_sec is None

        observed_timeouts.clear()
        mock_result[0] = BoundedSubprocessResult(
            returncode=124, stdout="", stderr="", duration_ms=5, timed_out=True
        )
        res_uncapped = sb.run_verify(wt, "pytest -q")
        assert observed_timeouts == [600.0]
        assert res_uncapped.exit_code == 124
        assert "after 600s" in res_uncapped.stderr

        # Cancellation still yields exit 143 cleanly
        mock_result[0] = BoundedSubprocessResult(
            returncode=143, stdout="", stderr="", duration_ms=2, cancelled=True
        )
        res_cancel = sb.run_verify(wt, "pytest -q")
        assert res_cancel.exit_code == 143


def test_extract_agent_show_state_precedence_and_terminal_error_entry() -> None:
    """Verify FIX-029 state precedence (active > failed > idle) and window-safe error detection."""
    from forgecruise.ade.orca import _extract_agent_show_state, _extract_terminal_error_entry

    # 1. Active > Failed > Idle > Unknown across top-level and all places[].{state, mainAgentState}
    assert (
        _extract_agent_show_state(
            {"ok": True, "result": {"places": [{"state": "done", "mainAgentState": "working"}]}}
        )
        == "working"
    )
    assert (
        _extract_agent_show_state(
            {
                "ok": True,
                "result": {
                    "places": [
                        {"state": "done", "mainAgentState": "done"},
                        {"state": "working", "mainAgentState": "done"},
                    ]
                },
            }
        )
        == "working"
    )
    assert (
        _extract_agent_show_state(
            {
                "ok": True,
                "result": {
                    "state": "done",
                    "places": [{"state": "failed"}, {"mainAgentState": "running"}],
                },
            }
        )
        == "running"
    )
    assert (
        _extract_agent_show_state(
            {
                "ok": True,
                "result": {
                    "mainAgentState": "done",
                    "places": [{"state": "failed", "mainAgentState": "done"}],
                },
            }
        )
        == "failed"
    )
    assert (
        _extract_agent_show_state(
            {"ok": True, "result": {"places": [{"state": "done", "mainAgentState": "done"}]}}
        )
        == "done"
    )
    assert (
        _extract_agent_show_state(
            {
                "ok": True,
                "state": "idle",
                "result": {"places": [{"state": "unknown_state"}]},
            }
        )
        == "idle"
    )
    assert (
        _extract_agent_show_state(
            {"ok": True, "result": {"places": [{"state": "streaming_tools"}]}}
        )
        == ""
    )

    # 2. Fresh launch limited=True with scrolled-off initial prompt + trailing error entry
    live_175_payload = {
        "ok": True,
        "result": {
            "limited": True,
            "entries": [
                {"kind": "tool", "name": "run_command", "text": "pytest -q"},
                {"kind": "error", "text": "⚠ There was a network issue. Please try again."},
            ],
        },
    }
    assert (
        _extract_terminal_error_entry(live_175_payload, prior_entry_count=0, prompt_text="Fix bug")
        == "⚠ There was a network issue. Please try again."
    )

    # Blank error entry uses deterministic fallback message; trailing tool/empty reply does not mask
    blank_error_payload = {
        "ok": True,
        "result": {
            "entries": [
                {"role": "user", "text": "Fix bug"},
                {"kind": "error", "text": "   "},
                {"kind": "tool", "name": "status", "text": "done"},
                {"role": "assistant", "text": ""},
            ]
        },
    }
    assert (
        _extract_terminal_error_entry(
            blank_error_payload, prior_entry_count=0, prompt_text="Fix bug"
        )
        == "Orca agent session ended with an error entry"
    )

    # 3. Prior-turn error followed by new prompt + clean assistant reply returns None
    recovered_payload = {
        "ok": True,
        "result": {
            "limited": False,
            "entries": [
                {"role": "user", "text": "Old prompt"},
                {"kind": "error", "text": "Transient failure"},
                {"role": "user", "text": "New prompt"},
                {"role": "assistant", "text": "Completed cleanly."},
            ],
        },
    }
    assert (
        _extract_terminal_error_entry(
            recovered_payload, prior_entry_count=2, prompt_text="New prompt"
        )
        is None
    )

    # Transient mid-turn error followed by final assistant reply returns None
    transient_then_reply = {
        "ok": True,
        "result": {
            "entries": [
                {"role": "user", "text": "Fix bug"},
                {"kind": "error", "text": "Retrying after transient error"},
                {"kind": "message", "role": "assistant", "text": "All tests pass."},
            ]
        },
    }
    assert (
        _extract_terminal_error_entry(
            transient_then_reply, prior_entry_count=0, prompt_text="Fix bug"
        )
        is None
    )

    # 4. Continued session limited=True without prompt/request match returns None
    ambiguous_limited = {
        "ok": True,
        "result": {
            "limited": True,
            "entries": [
                {"role": "user", "text": "Earlier prompt"},
                {"kind": "error", "text": "Stale error from earlier turn"},
            ],
        },
    }
    assert (
        _extract_terminal_error_entry(
            ambiguous_limited, prior_entry_count=50, prompt_text="Current prompt"
        )
        is None
    )

    # 5. Continued session limited=True WITH prompt match at index 98 and error at index 99
    #    must NOT apply max(prior_entry_count=100, 99) on a shifted sliding window
    shifted_entries: list[dict[str, Any]] = [
        {"kind": "tool", "name": "noop", "text": f"entry-{i}"} for i in range(98)
    ]
    shifted_entries.append({"role": "user", "text": "Current shifted prompt"})
    shifted_entries.append({"kind": "error", "text": "Shifted window error"})
    assert (
        _extract_terminal_error_entry(
            {"ok": True, "result": {"limited": True, "entries": shifted_entries}},
            prior_entry_count=100,
            prompt_text="Current shifted prompt",
        )
        == "Shifted window error"
    )

    # 6. Request ID attribution isolates current turn error vs prior turn error
    req_tagged = {
        "ok": True,
        "result": {
            "limited": True,
            "entries": [
                {"requestId": "req-old", "kind": "error", "text": "Old error"},
                {"requestId": "req-new", "role": "assistant", "text": "New reply"},
            ],
        },
    }
    assert (
        _extract_terminal_error_entry(req_tagged, prior_entry_count=10, request_id="req-new")
        is None
    )
    assert (
        _extract_terminal_error_entry(req_tagged, prior_entry_count=10, request_id="req-old")
        == "Old error"
    )


def test_orca_poll_agent_show_fallback_and_terminal_error_fast_fail(tmp_path: Path) -> None:
    """Verify FIX-029 live Orca 1.4.323 agent_show fallback, fresh read, and error fail-fast."""
    calls: list[list[str]] = []
    now = [0.0]
    scenario = "run_175_error"
    read_step = 0
    show_step = 0

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal read_step, show_step
        calls.append(list(argv))
        sub = argv[1:3]

        if sub == ["agent", "launch"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "outcome": {
                                "kind": "structured",
                                "handle": "orca_session_id:live-175",
                            },
                            "receipt": {"mode": "structured"},
                            "prompt": {
                                "delivery": "submit",
                                "outcome": "journaled",
                                "messageId": "msg-175",
                            },
                        },
                    }
                ),
                stderr="",
            )

        if sub == ["agent", "read"]:
            read_step += 1
            if scenario == "run_175_error":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "state": None,
                                "limited": True,
                                "entries": [
                                    {"kind": "tool", "name": "edit_file", "text": "edited"},
                                    {
                                        "kind": "error",
                                        "text": "⚠ There was a network issue. Try again later.",
                                    },
                                ],
                            },
                        }
                    ),
                    stderr="",
                )
            if scenario == "late_assistant_reply":
                if read_step == 1:
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout=json.dumps(
                            {
                                "ok": True,
                                "result": {
                                    "state": None,
                                    "limited": True,
                                    "entries": [
                                        {"kind": "tool", "name": "run_command", "text": "pytest"},
                                    ],
                                },
                            }
                        ),
                        stderr="",
                    )
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "state": None,
                                "limited": True,
                                "entries": [
                                    {"kind": "tool", "name": "run_command", "text": "pytest"},
                                    {
                                        "kind": "message",
                                        "role": "assistant",
                                        "text": "Late-arriving final reply captured.",
                                    },
                                ],
                            },
                        }
                    ),
                    stderr="",
                )
            if scenario == "fresh_read_resumes_working":
                if read_step == 1:
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout=json.dumps({"ok": True, "result": {"state": None, "entries": []}}),
                        stderr="",
                    )
                if read_step == 2:
                    # Mandatory fresh read reports newer active state -> must keep polling
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout=json.dumps(
                            {"ok": True, "result": {"state": "working", "entries": []}}
                        ),
                        stderr="",
                    )
                if read_step == 3:
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout=json.dumps({"ok": True, "result": {"state": None, "entries": []}}),
                        stderr="",
                    )
                if read_step == 4:
                    # Mandatory fresh read reports explicit unknown state -> must keep polling
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout=json.dumps(
                            {"ok": True, "result": {"state": "streaming_tools", "entries": []}}
                        ),
                        stderr="",
                    )
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "state": "idle",
                                "entries": [
                                    {"role": "assistant", "text": "Finished after resumed work."}
                                ],
                            },
                        }
                    ),
                    stderr="",
                )
            if scenario == "show_active_precedence_then_done":
                if read_step <= 3:
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout=json.dumps({"ok": True, "result": {"entries": []}}),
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
                                    {"role": "assistant", "text": "Completed after active places."}
                                ]
                            },
                        }
                    ),
                    stderr="",
                )
            if scenario == "show_failed_beats_idle":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"ok": True, "result": {"entries": []}}),
                    stderr="",
                )
            if scenario == "show_cli_err_then_idle":
                if read_step == 1:
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout=json.dumps({"ok": True, "result": {"entries": []}}),
                        stderr="",
                    )
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "state": "idle",
                                "entries": [
                                    {"role": "assistant", "text": "Recovered after show error."}
                                ],
                            },
                        }
                    ),
                    stderr="",
                )
            if scenario == "fresh_read_cli_err":
                if read_step == 1:
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout=json.dumps({"ok": True, "result": {"entries": []}}),
                        stderr="",
                    )
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout=json.dumps(
                        {"ok": False, "error": {"code": "ipc_error", "message": "fresh read fail"}}
                    ),
                    stderr="",
                )
            if scenario == "direct_idle_with_error_tail":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "state": "idle",
                                "entries": [
                                    {"role": "user", "text": "task"},
                                    {"kind": "error", "text": "Provider rate limit exceeded"},
                                ],
                            },
                        }
                    ),
                    stderr="",
                )

        if sub == ["agent", "show"]:
            show_step += 1
            if scenario in {
                "run_175_error",
                "late_assistant_reply",
                "fresh_read_resumes_working",
                "fresh_read_cli_err",
            }:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "places": [{"state": "done", "mainAgentState": "done"}],
                            },
                        }
                    ),
                    stderr="",
                )
            if scenario == "show_active_precedence_then_done":
                if show_step == 1:
                    # Single place: state=done, mainAgentState=working -> active wins
                    payload_show = {
                        "ok": True,
                        "result": {"places": [{"state": "done", "mainAgentState": "working"}]},
                    }
                elif show_step == 2:
                    # Multi-place [done, working] -> active wins
                    payload_show = {
                        "ok": True,
                        "result": {
                            "places": [
                                {"state": "done", "mainAgentState": "done"},
                                {"state": "working", "mainAgentState": "working"},
                            ]
                        },
                    }
                else:
                    payload_show = {
                        "ok": True,
                        "result": {"places": [{"state": "done", "mainAgentState": "done"}]},
                    }
                return subprocess.CompletedProcess(
                    argv, 0, stdout=json.dumps(payload_show), stderr=""
                )
            if scenario == "show_failed_beats_idle":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "places": [{"state": "failed", "mainAgentState": "done"}],
                            },
                        }
                    ),
                    stderr="",
                )
            if scenario == "show_cli_err_then_idle":
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout=json.dumps(
                        {"ok": False, "error": {"code": "ipc_error", "message": "temporary show"}}
                    ),
                    stderr="",
                )

        raise AssertionError(f"Unexpected Orca command ({scenario}): {argv}")

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=fake_orca,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=0,
    )
    runner = OrcaAgentRunner(
        orca_config=OrcaConfig(surface="chat", poll_interval_sec=1.0),
        client=client,
        monotonic_fn=lambda: now[0],
        sleep_fn=lambda s: now.__setitem__(0, now[0] + max(s, 1.0)),
    )
    req = CodingRequest(
        run_id="run-175",
        spec=_sample_spec(),
        worktree_path=tmp_path,
        base_sha="a" * 40,
        timeout_sec=1800,
    )

    def _reset(next_scenario: str) -> None:
        nonlocal scenario, read_step, show_step
        calls.clear()
        now[0] = 0.0
        read_step = 0
        show_step = 0
        scenario = next_scenario

    # 1. Exact live Orca 1.4.323 run-175 scenario: fails fast on first poll without hanging
    _reset("run_175_error")
    with pytest.raises(
        RunnerExecutionError, match=r"⚠ There was a network issue\. Try again later\."
    ) as exc_175:
        runner.run_coding(req, [])
    assert not isinstance(exc_175.value, OrcaCancellationUnconfirmedError)
    assert now[0] == 0.0
    assert [c[1:3] for c in calls] == [
        ["agent", "launch"],
        ["agent", "read"],
        ["agent", "show"],
        ["agent", "read"],
    ]

    # 2. Missing state -> agent_show done -> mandatory fresh read captures late final reply
    _reset("late_assistant_reply")
    res_late = runner.run_coding(req, [])
    assert res_late.output_log == "Late-arriving final reply captured."
    assert [c[1:3] for c in calls] == [
        ["agent", "launch"],
        ["agent", "read"],
        ["agent", "show"],
        ["agent", "read"],
    ]

    # 3. Missing state -> agent_show done -> fresh read reports working / unknown -> keeps polling
    _reset("fresh_read_resumes_working")
    res_resumed = runner.run_coding(req, [])
    assert res_resumed.output_log == "Finished after resumed work."
    assert [c[1:3] for c in calls] == [
        ["agent", "launch"],
        ["agent", "read"],
        ["agent", "show"],
        ["agent", "read"],  # working -> continue polling
        ["agent", "read"],
        ["agent", "show"],
        ["agent", "read"],  # streaming_tools -> continue polling
        ["agent", "read"],  # idle -> done
    ]

    # 4. Active beats idle across single place and multi-place until all places done
    _reset("show_active_precedence_then_done")
    res_prec = runner.run_coding(req, [])
    assert res_prec.output_log == "Completed after active places."
    assert [c[1:3] for c in calls] == [
        ["agent", "launch"],
        ["agent", "read"],
        ["agent", "show"],  # done + working -> continue
        ["agent", "read"],
        ["agent", "show"],  # [done, working] -> continue
        ["agent", "read"],
        ["agent", "show"],  # done -> mandatory fresh read
        ["agent", "read"],
    ]

    # 5. Failed beats idle in agent_show -> raises RunnerExecutionError immediately
    _reset("show_failed_beats_idle")
    with pytest.raises(RunnerExecutionError, match="Orca agent session failed") as exc_fail:
        runner.run_coding(req, [])
    assert not isinstance(exc_fail.value, OrcaCancellationUnconfirmedError)
    assert [c[1:3] for c in calls] == [
        ["agent", "launch"],
        ["agent", "read"],
        ["agent", "show"],
    ]

    # 6. Transient agent_show CLI error is treated as unknown and continues polling safely
    _reset("show_cli_err_then_idle")
    res_show_err = runner.run_coding(req, [])
    assert res_show_err.output_log == "Recovered after show error."
    assert [c[1:3] for c in calls] == [
        ["agent", "launch"],
        ["agent", "read"],
        ["agent", "show"],
        ["agent", "read"],
    ]

    # 7. Mandatory fresh agent_read failure after agent_show idle preserves worktree
    _reset("fresh_read_cli_err")
    with pytest.raises(OrcaCancellationUnconfirmedError, match="agent read") as exc_fresh_fail:
        runner.run_coding(req, [])
    assert exc_fresh_fail.value.preserve_worktree is True

    # 8. Direct idle state from agent_read with trailing error entry also fails fast
    _reset("direct_idle_with_error_tail")
    with pytest.raises(RunnerExecutionError, match="Provider rate limit exceeded") as exc_direct:
        runner.run_coding(req, [])
    assert not isinstance(exc_direct.value, OrcaCancellationUnconfirmedError)
    assert [c[1:3] for c in calls] == [["agent", "launch"], ["agent", "read"]]


def test_orca_worktree_sandbox_assembles_pinned_submodules_across_all_three_checkouts(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FEAT-075: OrcaWorktreeSandbox assembles pinned OIDs in prepare/existing/promotion paths."""
    from forgecruise.config import SubmoduleMode

    sub_src = tmp_path / "orca-sub-mirror"
    sub_src.mkdir()
    _git(sub_src, "init", "-b", "main")
    _git(sub_src, "config", "user.name", "Test")
    _git(sub_src, "config", "user.email", "test@example.com")
    (sub_src / "lib.txt").write_text("orca-v1\n", encoding="utf-8")
    _git(sub_src, "add", "lib.txt")
    _git(sub_src, "commit", "-m", "v1")
    oid_v1 = _git(sub_src, "rev-parse", "HEAD")

    (sub_src / "lib.txt").write_text("orca-v2\n", encoding="utf-8")
    _git(sub_src, "add", "lib.txt")
    _git(sub_src, "commit", "-m", "v2")
    oid_v2 = _git(sub_src, "rev-parse", "HEAD")

    _git(temp_repo, "update-index", "--add", "--cacheinfo", f"160000,{oid_v1},vendor/libA")
    _git(temp_repo, "commit", "-m", "pin v1")

    _git(temp_repo, "checkout", "-b", "feat/orca-v2")
    _git(temp_repo, "update-index", "--add", "--cacheinfo", f"160000,{oid_v2},vendor/libA")
    _git(temp_repo, "commit", "-m", "pin v2")
    _git(temp_repo, "checkout", "main")

    orca_wt_root = tmp_path / "orca-wts"
    orca_wt_root.mkdir()
    listed_root = tmp_path / "linked-wts"
    listed_root.symlink_to(orca_wt_root, target_is_directory=True)
    created_wts: dict[str, Path] = {}

    class _SubmoduleFakeOrcaClient(OrcaCLIClient):
        def __init__(self) -> None:
            self.environment = "local"

        def repo_list(self) -> list[dict[str, Any]]:
            return [{"id": "repo_sub", "path": str(temp_repo.resolve())}]

        def worktree_list_payload(
            self, *, repo_selector: str | None = None, limit: int | None = None
        ) -> dict[str, Any]:
            _ = repo_selector, limit
            items = []
            for wt_id, wt_path in created_wts.items():
                if wt_path.is_dir():
                    br = _git(wt_path, "symbolic-ref", "--short", "-q", "HEAD")
                    items.append(
                        {
                            "id": wt_id,
                            "repoId": "repo_sub",
                            "path": str(listed_root / wt_path.name),
                            "branch": br,
                        }
                    )
            return {"ok": True, "result": {"worktrees": items}}

        def worktree_create(
            self,
            *,
            repo_selector: str,
            name: str,
            base_branch: str | None = None,
            branch: str | None = None,
            setup_policy: str | None = None,
        ) -> dict[str, Any]:
            _ = repo_selector, setup_policy
            wt_path = orca_wt_root / name
            if branch:
                _git(
                    temp_repo, "worktree", "add", "-b", branch, str(wt_path), base_branch or "HEAD"
                )
            else:
                _git(temp_repo, "worktree", "add", "--detach", str(wt_path), base_branch or "HEAD")
            wt_id = f"repo_sub::{wt_path}"
            created_wts[wt_id] = wt_path
            return {
                "ok": True,
                "result": {"worktree": {"id": wt_id, "repoId": "repo_sub", "path": str(wt_path)}},
            }

        def worktree_rm(self, selector: str, *, force: bool = False) -> dict[str, Any]:
            _ = force
            wt_id = selector.removeprefix("id:")
            wt_path = created_wts.pop(wt_id, None)
            if wt_path and wt_path.exists():
                subprocess.run(
                    [
                        "/usr/bin/git",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "worktree",
                        "remove",
                        "--force",
                        "--force",
                        str(wt_path),
                    ],
                    cwd=temp_repo,
                    check=False,
                    capture_output=True,
                )
            return {"ok": True}

    sb = OrcaWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        client=_SubmoduleFakeOrcaClient(),
        worktrees_root=orca_wt_root,
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={"vendor/libA": str(sub_src)},
    )

    with monkeypatch.context() as patch:

        def fail_assembly(*args: Any, **kwargs: Any) -> None:
            raise WorkspaceError("assembly failed")

        patch.setattr(sb, "_assemble_submodules_for_worktree", fail_assembly)
        with pytest.raises(WorkspaceError, match="assembly failed"):
            sb.prepare_worktree("FEAT-075-FAIL", "fc/FEAT-075-fail", "main")
        assert not created_wts
        assert not (orca_wt_root / "FEAT-075-FAIL").exists()
        assert not sb._worktree_refs

    # 1. prepare_worktree -> oid_v1
    wt1, _ = sb.prepare_worktree("FEAT-075-O1", "fc/FEAT-075-o1", "main")
    try:
        assert (wt1 / "vendor/libA/lib.txt").read_text(encoding="utf-8") == "orca-v1\n"
        assert _git(wt1 / "vendor/libA", "rev-parse", "HEAD") == oid_v1
    finally:
        sb.cleanup_worktree(wt1)

    # 2. checkout_existing_branch -> oid_v2
    wt2, _ = sb.checkout_existing_branch("FEAT-075-O2", "feat/orca-v2", "main")
    try:
        reused, _ = sb.checkout_existing_branch("FEAT-075-O2", "feat/orca-v2", "main")
        assert reused.samefile(wt2)
        assert (wt2 / "vendor/libA/lib.txt").read_text(encoding="utf-8") == "orca-v2\n"
        assert _git(wt2 / "vendor/libA", "rev-parse", "HEAD") == oid_v2
        _git(wt2, "config", "diff.ignoreSubmodules", "all")
        edited = wt2 / "vendor/libA/lib.txt"
        edited.write_text("local edits")
        assert _git(wt2, "status", "--porcelain") == ""
        with pytest.raises(WorkspaceError, match="dirty Orca"):
            sb.checkout_existing_branch("FEAT-075-O2", "feat/orca-v2", "main")
        assert edited.read_text() == "local edits"
        assert wt2 in created_wts.values()
        _git(wt2, "config", "--unset", "diff.ignoreSubmodules")
    finally:
        sb.cleanup_worktree(wt2)

    # 3. prepare_promotion_worktree -> oid_v2
    wt3, _, _ = sb.prepare_promotion_worktree("PROMOTE-075-O3", "feat/orca-v2", "main")
    try:
        with monkeypatch.context() as patch:
            patch.setenv("HOME", str(tmp_path))
            listed_root = Path("~/linked-wts")
            reused, _, _ = sb.prepare_promotion_worktree("PROMOTE-075-O3", "feat/orca-v2", "main")
            assert reused.samefile(wt3)
        listed_root = tmp_path / "linked-wts"
        assert (wt3 / "vendor/libA/lib.txt").read_text(encoding="utf-8") == "orca-v2\n"
        assert _git(wt3 / "vendor/libA", "rev-parse", "HEAD") == oid_v2
        (wt3 / "vendor").rename(wt3 / "real-vendor")
        (wt3 / "vendor").symlink_to("real-vendor", target_is_directory=True)
        with pytest.raises(WorkspaceError, match="Refusing symlinked submodule"):
            sb.prepare_promotion_worktree("PROMOTE-075-O3", "feat/orca-v2", "main")
    finally:
        sb.cleanup_worktree(wt3)

    # 4. Reusing an Orca worktree after a submodule is removed/relocated cleans stale nested .git
    sub_b = tmp_path / "orca-sub-b"
    sub_b.mkdir()
    _git(sub_b, "init", "-b", "main")
    _git(sub_b, "config", "user.name", "Test")
    _git(sub_b, "config", "user.email", "test@example.com")
    (sub_b / "b.txt").write_text("sub-b\n", encoding="utf-8")
    _git(sub_b, "add", "b.txt")
    _git(sub_b, "commit", "-m", "b1")
    oid_b = _git(sub_b, "rev-parse", "HEAD")

    sb_reuse = OrcaWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        client=_SubmoduleFakeOrcaClient(),
        worktrees_root=orca_wt_root,
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={"vendor/libA": str(sub_src), "vendor/libB": str(sub_b)},
    )
    wt_reuse, _ = sb_reuse.prepare_worktree("FEAT-075-REUSE", "fc/FEAT-075-reuse", "main")
    try:
        assert (wt_reuse / "vendor/libA/.git").is_dir()
        # Add a read-only file inside the old submodule to ensure clean -ffd + chmod handles it
        ro_file = wt_reuse / "vendor/libA/readonly.txt"
        ro_file.write_text("ro\n", encoding="utf-8")
        ro_file.chmod(0o444)

        # Target branch drops vendor/libA and adds vendor/libB
        _git(temp_repo, "rm", "--cached", "vendor/libA")
        (temp_repo / "vendor/libB").mkdir(parents=True, exist_ok=True)
        _git(temp_repo, "update-index", "--add", "--cacheinfo", f"160000,{oid_b},vendor/libB")
        _git(temp_repo, "commit", "-m", "drop libA add libB")

        # Re-run prepare_worktree reusing the existing Orca worktree
        wt_again, _ = sb_reuse.prepare_worktree("FEAT-075-REUSE", "fc/FEAT-075-reuse", "main")
        assert wt_again.resolve() == wt_reuse.resolve()
        assert not (wt_again / "vendor/libA").exists()
        assert (wt_again / "vendor/libB/b.txt").read_text(encoding="utf-8") == "sub-b\n"
        assert _git(wt_again / "vendor/libB", "rev-parse", "HEAD") == oid_b
        assert (
            _git(
                wt_again,
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--ignore-submodules=none",
            )
            == ""
        )
    finally:
        sb_reuse.cleanup_worktree(wt_reuse)
