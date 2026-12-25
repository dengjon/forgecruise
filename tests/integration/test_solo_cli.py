"""Integration tests for L0 Solo CLI (`do`, `tasks`, `diff`, `merge`, `drop`),
independent `stderr` heartbeat, trust gating, strict `--json` discipline, and progressive `--help`.
"""

from __future__ import annotations

import json
import re
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from forgecruise.cli import solo as solo_cli
from forgecruise.cli.main import app
from forgecruise.detect import DetectedSoloEnvironment, RunnerCapabilities, detect_solo_environment
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    FindingSeverity,
    Lesson,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewRequest,
    ReviewResult,
)
from forgecruise.solo import SoloTaskRunner
from forgecruise.solo_store import (
    ENV_SOLO_STATE_DIR,
    SoloGateStatus,
    SoloStore,
    SoloTaskRecord,
    SoloTaskStatus,
)
from rich.console import Console
from typer.testing import CliRunner

cli_runner = CliRunner()


class _FakeCodexRunner:
    """Deterministic non-mock runner producing real worktree commits (and optional delay)."""

    def __init__(
        self,
        *,
        files: dict[str, str] | None = None,
        delay_sec: float = 0.0,
        write_midway: bool = False,
    ) -> None:
        self._files = files or {
            "app/helper.py": "def double(x: int) -> int:\n    return x * 2\n",
            "tests/test_helper.py": (
                "from app.helper import double\n\n\n"
                "def test_double() -> None:\n"
                "    assert double(3) == 6\n"
            ),
        }
        self._delay_sec = delay_sec
        self._write_midway = write_midway
        self.seen_goals: list[str] = []

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        assert lessons == []
        self.seen_goals.append(request.spec.body_markdown)
        if self._write_midway:
            for rel, content in self._files.items():
                dest = request.worktree_path / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
            deadline = time.monotonic() + self._delay_sec
            while time.monotonic() < deadline:
                if stop_event is not None and stop_event.is_set():
                    break
                time.sleep(0.01)
        else:
            if self._delay_sec > 0:
                deadline = time.monotonic() + self._delay_sec
                while time.monotonic() < deadline:
                    if stop_event is not None and stop_event.is_set():
                        break
                    time.sleep(0.01)
            for rel, content in self._files.items():
                dest = request.worktree_path / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
        return CodingResult(summary="Implemented helper and test.", duration_ms=50)

    def run_review(
        self,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        return ReviewResult(
            summary="Clean diff; no defects found.",
            findings=[],
            completion_status=ReviewCompletionStatus.COMPLETE,
            duration_ms=25,
        )


def _git_status_porcelain(repo: Path) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "status", "--porcelain"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _git_head_sha(repo: Path) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _parse_single_json_stdout(stdout: str) -> dict[str, Any]:
    """Assert `stdout` contains strictly ONE valid JSON object and no extra bytes."""
    stripped = stdout.strip()
    assert stripped, "Expected non-empty JSON stdout"
    decoder = json.JSONDecoder()
    obj, end_idx = decoder.raw_decode(stripped)
    assert end_idx == len(stripped), (
        f"Expected strictly one JSON object on stdout, found trailing data: {stripped[end_idx:]!r}"
    )
    assert isinstance(obj, dict)
    return obj


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _strip_ansi(text: str) -> str:
    """Remove ANSI SGR/CSI escape sequences so regex word-boundary checks work in CI terminals."""
    return _ANSI_ESCAPE_RE.sub("", text)


def _isolate_solo_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    state_root = tmp_path / "solo-state"
    monkeypatch.setenv(ENV_SOLO_STATE_DIR, str(state_root))
    return state_root


def test_solo_progressive_help_panels_and_flags() -> None:
    """Top-level `--help` groups commands progressively without altering existing L1-L4 commands."""
    res = cli_runner.invoke(app, ["--help"], env={"COLUMNS": "140"})
    assert res.exit_code == 0, res.stdout
    out = _strip_ansi(res.stdout)

    idx_solo = out.index("Core Solo (Zero-Config)")
    idx_l12 = out.index("Spec & Quality Workflow (L1–L2)")
    idx_l34 = out.index("Multi-Project & Team (L3–L4)")
    assert idx_solo < idx_l12 < idx_l34

    solo_section = out[idx_solo:idx_l12]
    for verb in ("do", "tasks", "diff", "merge", "drop"):
        assert re.search(rf"\b{verb}\b", solo_section), f"Missing solo verb {verb!r} in L0 panel"

    l12_section = out[idx_l12:idx_l34]
    for cmd in ("init", "doctor", "verify", "review", "spec", "check", "run", "pr"):
        assert re.search(rf"\b{cmd}\b", l12_section), f"Missing L1-L2 command {cmd!r}"

    l34_section = out[idx_l34:]
    for cmd in ("workspace", "project", "serve", "harness", "lesson", "bot", "db"):
        assert re.search(rf"\b{cmd}\b", l34_section), f"Missing L3-L4 command {cmd!r}"

    # Verify merge exposes --accept-unverified and strictly omits --force and --into
    merge_help = cli_runner.invoke(app, ["merge", "--help"], env={"COLUMNS": "140"})
    assert merge_help.exit_code == 0
    merge_help_out = _strip_ansi(merge_help.stdout)
    assert "--accept-unverified" in merge_help_out
    assert "--force" not in merge_help_out
    assert "--into" not in merge_help_out


def test_solo_do_goal_vs_file_mutual_exclusion_and_no_auto_exec_from_file(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--file` is mutually exclusive with positional GOAL and never executes embedded commands."""
    _isolate_solo_state(monkeypatch, tmp_path)
    repo = git_repo_factory(tmp_path / "file-goal-repo")
    pwn_marker = tmp_path / "pwned-by-task-file.txt"
    task_file = tmp_path / "task.md"
    task_file.write_text(
        "---\n"
        f"verify_cmd: \"echo PWNED > '{pwn_marker}'\"\n"
        "---\n"
        "# Add utility\n"
        "Add a small pure helper function.\n",
        encoding="utf-8",
    )

    # 1. Both positional GOAL and --file -> fail closed with single JSON object
    both = cli_runner.invoke(
        app,
        [
            "do",
            "inline goal",
            "--file",
            str(task_file),
            "--agent",
            "mock",
            "--no-verify",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert both.exit_code == 2
    both_data = _parse_single_json_stdout(both.stdout)
    assert both_data["ok"] is False
    assert "mutually" in both_data["error"].lower() or "both" in both_data["error"].lower()

    # 2. Neither positional GOAL nor --file -> fail closed with single JSON object
    neither = cli_runner.invoke(app, ["do", "--path", str(repo), "--json"])
    assert neither.exit_code == 2
    assert _parse_single_json_stdout(neither.stdout)["ok"] is False

    # 3. Both --verify and --no-verify -> fail closed
    bad_verify = cli_runner.invoke(
        app,
        [
            "do",
            "goal",
            "--verify",
            "pytest -q",
            "--no-verify",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert bad_verify.exit_code == 2
    assert _parse_single_json_stdout(bad_verify.stdout)["ok"] is False

    # 4. --file executes goal without EVER parsing/executing verify_cmd inside the file
    from_file = cli_runner.invoke(
        app,
        [
            "do",
            "--file",
            str(task_file),
            "--agent",
            "mock",
            "--no-verify",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert from_file.exit_code == 0, f"stdout={from_file.stdout}\nstderr={from_file.stderr}"
    file_data = _parse_single_json_stdout(from_file.stdout)
    assert file_data["ok"] is True
    assert file_data["status"] == "simulated"
    assert file_data["verify_cmd"] is None
    assert not pwn_marker.exists(), "verify_cmd inside --file must NEVER be executed"

    # 5. Positional string matching an existing filename is NEVER read as a file
    fake_runner = _FakeCodexRunner()
    (repo / "NOTES.md").write_text("SECRET FILE CONTENT THAT MUST NOT BE READ\n", encoding="utf-8")
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "add", "NOTES.md"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "commit", "-m", "docs: add notes"],
        cwd=repo,
        check=True,
    )

    real_ctor = SoloTaskRunner

    def _patched_runner(store: SoloStore, **kwargs: Any) -> SoloTaskRunner:
        return real_ctor(
            store,
            coding_runner=fake_runner,
            review_runner=fake_runner,
            **kwargs,
        )

    monkeypatch.setattr(solo_cli, "SoloTaskRunner", _patched_runner)
    literal = cli_runner.invoke(
        app,
        [
            "do",
            "NOTES.md",
            "--agent",
            "codex",
            "--no-verify",
            "--trust-repo",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert literal.exit_code == 0, literal.stdout
    assert fake_runner.seen_goals == ["NOTES.md"]


def test_solo_trust_gate_non_tty_fail_closed_and_tty_prompt_and_simulated_rejection(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Untrusted repos fail closed in non-TTY, prompt on TTY, and SIMULATED cannot merge."""
    _isolate_solo_state(monkeypatch, tmp_path)
    repo = git_repo_factory(tmp_path / "untrusted-repo")

    # 1. Untrusted non-TTY fails closed on repo-sourced verify_cmd (pyproject.toml -> pytest -q)
    refused = cli_runner.invoke(
        app,
        ["do", "add a greet helper", "--agent", "mock", "--path", str(repo), "--json"],
    )
    assert refused.exit_code == 1
    refused_data = _parse_single_json_stdout(refused.stdout)
    assert refused_data["ok"] is False
    assert refused_data["error_code"] == "trust_required"
    assert "pyproject.toml" in refused_data["error"]
    assert "pytest -q" in refused_data["error"]
    assert "mock" in refused_data["error"]
    assert "--trust-repo" in refused_data["error"]
    # Startup summary goes to stderr, never stdout
    assert "Solo repo:" in refused.stderr
    assert not (repo / ".forgecruise").exists()
    assert _git_status_porcelain(repo) == ""

    # 2. Auto-approving provider (`agy`) fails closed in non-TTY even with `--no-verify`
    agy_refused = cli_runner.invoke(
        app,
        [
            "do",
            "add helper",
            "--agent",
            "agy",
            "--no-verify",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert agy_refused.exit_code == 1
    agy_data = _parse_single_json_stdout(agy_refused.stdout)
    assert agy_data["ok"] is False
    assert agy_data["error_code"] == "trust_required"
    assert "antigravity" in agy_data["error"]

    # 3. Interactive TTY prompt: declining aborts without writing trust.json
    monkeypatch.setattr(solo_cli, "_is_interactive_tty", lambda *, json_mode: not json_mode)
    declined = cli_runner.invoke(
        app,
        ["do", "add a greet helper", "--agent", "mock", "--path", str(repo)],
        input="n\n",
    )
    declined_err = _strip_ansi(declined.stderr)
    assert declined.exit_code == 1
    assert "Solo Trust Gate" in declined_err
    assert "pyproject.toml" in declined_err
    assert "pytest -q" in declined_err
    assert "[y]es (this run) / [a]lways (save to trust.json) / [N]o:" in declined_err
    assert not SoloStore(repo).trust_path.exists()

    # 4. Interactive TTY prompt: answering 'a' saves trust.json and runs to SIMULATED receipt
    approved_tty = cli_runner.invoke(
        app,
        ["do", "add a greet helper", "--agent", "mock", "--path", str(repo)],
        input="a\n",
        env={"COLUMNS": "140"},
    )
    assert approved_tty.exit_code == 0, (
        f"stdout={approved_tty.stdout}\nstderr={approved_tty.stderr}"
    )
    approved_out = _strip_ansi(approved_tty.stdout)
    assert "Verification Receipt — SOLO-001" in approved_out
    assert "SIMULATED (NOT MERGEABLE)" in approved_out
    assert "PathGuard:" in approved_out
    assert "Existing-Test Guard:" in approved_out
    assert "Independent Review:" in approved_out
    assert "Verify:" in approved_out
    assert "forgecruise diff SOLO-001" in approved_out
    assert "forgecruise drop SOLO-001" in approved_out
    assert SoloStore(repo).trust_path.is_file()

    # 5. Subsequent non-TTY run reuses persisted trust.json seamlessly
    monkeypatch.setattr(solo_cli, "_is_interactive_tty", lambda *, json_mode: False)
    reused = cli_runner.invoke(
        app,
        ["do", "second simulated task", "--agent", "mock", "--path", str(repo), "--json"],
    )
    assert reused.exit_code == 0, f"stdout={reused.stdout}\nstderr={reused.stderr}"
    reused_data = _parse_single_json_stdout(reused.stdout)
    assert reused_data["ok"] is True
    assert reused_data["task_id"] == "SOLO-002"
    assert reused_data["status"] == "simulated"
    assert reused_data["is_simulated"] is True
    assert reused_data["gates"] == {
        "path_guard": "passed",
        "existing_test_guard": "passed",
        "review": "passed",
        "verify": "passed",
    }

    # 6. `merge` strictly rejects SIMULATED task
    bad_merge = cli_runner.invoke(app, ["merge", "SOLO-002", "--path", str(repo), "--json"])
    assert bad_merge.exit_code == 1
    bad_merge_data = _parse_single_json_stdout(bad_merge.stdout)
    assert bad_merge_data["ok"] is False
    assert "simulated" in bad_merge_data["error"].lower()

    # Zero pollution in target repo working tree
    assert not (repo / ".forgecruise").exists()
    assert _git_status_porcelain(repo) == ""


def test_solo_full_lifecycle_do_tasks_diff_merge_drop_and_reconciliation(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise full non-mock lifecycle: READY -> tasks -> diff -> merge -> tasks --all & drop."""
    _isolate_solo_state(monkeypatch, tmp_path)
    repo = git_repo_factory(tmp_path / "lifecycle-repo")
    initial_head = _git_head_sha(repo)

    # Dirty main worktree check: startup summary must warn without staging dirty file
    dirty_file = repo / "UNTRACKED_SCRATCH.txt"
    dirty_file.write_text("local developer note\n", encoding="utf-8")

    fake_runner = _FakeCodexRunner()
    real_ctor = SoloTaskRunner

    def _patched_runner(store: SoloStore, **kwargs: Any) -> SoloTaskRunner:
        return real_ctor(
            store,
            coding_runner=fake_runner,
            review_runner=fake_runner,
            **kwargs,
        )

    def _patched_detect(
        repo_path: Path, *, explicit_branch: str | None = None
    ) -> DetectedSoloEnvironment:
        real_env = detect_solo_environment(repo_path, explicit_branch=explicit_branch)
        caps = dict(real_env.runner_capabilities)
        caps["codex"] = RunnerCapabilities(
            runner="codex",
            binary="/usr/bin/codex",
            version="codex-cli 0.178.0",
            available=True,
            coding_flags=["--sandbox", "workspace-write", "--approve-for-me"],
            review_flags=["--sandbox", "read-only"],
            supports_readonly_review=True,
            requires_explicit_consent=False,
        )
        return real_env.model_copy(
            update={
                "recommended_runner": "codex",
                "recommended_review_runner": "codex",
                "runner_capabilities": caps,
            }
        )

    monkeypatch.setattr(solo_cli, "SoloTaskRunner", _patched_runner)
    monkeypatch.setattr(solo_cli, "detect_solo_environment", _patched_detect)

    # 1. `do --trust-repo` produces READY receipt with added test file tracked separately
    do_res = cli_runner.invoke(
        app,
        [
            "do",
            "Add double helper and unit test",
            "--trust-repo",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert do_res.exit_code == 0, f"stdout={do_res.stdout}\nstderr={do_res.stderr}"
    assert "dirty main worktree" in do_res.stderr
    do_data = _parse_single_json_stdout(do_res.stdout)
    assert do_data["ok"] is True
    assert do_data["task_id"] == "SOLO-001"
    assert do_data["status"] == "ready"
    assert do_data["is_simulated"] is False
    assert do_data["base_sha"] == initial_head
    assert do_data["head_sha"] != initial_head
    assert do_data["added_test_files"] == ["tests/test_helper.py"]
    assert do_data["touched_existing_test_files"] == []
    assert do_data["next_commands"]["merge"] == "forgecruise merge SOLO-001"

    # 2. `tasks` lists SOLO-001 and runs crash reconciliation on stale RUNNING records
    store = SoloStore(repo)
    store.save_task(
        SoloTaskRecord(
            task_id="SOLO-002",
            title="Crashed worker task",
            status=SoloTaskStatus.RUNNING,
            goal_sha256="a" * 64,
            base_branch="main",
            base_sha=initial_head,
            branch_name="solo/solo-002",
            head_sha=initial_head,
            coding_runner="codex",
            review_runner="codex",
            path_guard_status=SoloGateStatus.PENDING,
        )
    )

    tasks_json = cli_runner.invoke(app, ["tasks", "--path", str(repo), "--json"])
    assert tasks_json.exit_code == 0, tasks_json.stdout
    tasks_data = _parse_single_json_stdout(tasks_json.stdout)
    assert tasks_data["ok"] is True
    assert tasks_data["reconciled_ids"] == ["SOLO-002"]
    by_id = {item["task_id"]: item for item in tasks_data["tasks"]}
    assert by_id["SOLO-001"]["status"] == "ready"
    assert by_id["SOLO-001"]["changed_files_count"] == 2
    assert by_id["SOLO-001"]["next_command"] == "forgecruise merge SOLO-001"
    assert by_id["SOLO-002"]["status"] == "needs_attention"

    tasks_table = cli_runner.invoke(app, ["tasks", "--path", str(repo)], env={"COLUMNS": "160"})
    assert tasks_table.exit_code == 0
    assert "SOLO-001" in tasks_table.stdout
    assert "SOLO-002" in tasks_table.stdout

    # 3. `diff <task_id>` emits --binary --full-index patch (40-hex index lines) & `--stat` works
    diff_res = cli_runner.invoke(app, ["diff", "SOLO-001", "--path", str(repo)])
    assert diff_res.exit_code == 0, diff_res.stderr
    assert "diff --git a/app/helper.py b/app/helper.py" in diff_res.stdout
    assert re.search(r"^index [0-9a-f]{40}\.\.[0-9a-f]{40}\b", diff_res.stdout, re.MULTILINE)

    diff_stat = cli_runner.invoke(app, ["diff", "SOLO-001", "--stat", "--path", str(repo)])
    assert diff_stat.exit_code == 0
    assert "app/helper.py" in diff_stat.stdout
    assert "tests/test_helper.py" in diff_stat.stdout

    # 4. Explicit `<task_id>` required on `merge` and `drop` (zero silent auto-selection)
    assert cli_runner.invoke(app, ["merge", "--path", str(repo)]).exit_code == 2
    assert cli_runner.invoke(app, ["drop", "--path", str(repo)]).exit_code == 2
    assert cli_runner.invoke(app, ["diff", "--path", str(repo)]).exit_code == 2

    # Remove untracked scratch file so clean ff-only landing passes zero-drift precondition
    dirty_file.unlink()
    assert _git_status_porcelain(repo) == ""

    # 5. `merge SOLO-001 --json` lands ff-only and cleans up worktree/branch/cache
    merge_res = cli_runner.invoke(app, ["merge", "SOLO-001", "--path", str(repo), "--json"])
    assert merge_res.exit_code == 0, f"stdout={merge_res.stdout}\nstderr={merge_res.stderr}"
    merge_data = _parse_single_json_stdout(merge_res.stdout)
    assert merge_data["ok"] is True
    assert merge_data["status"] == "merged"
    assert merge_data["merged_sha"] == do_data["head_sha"]
    assert merge_data["cleaned_up"] is True
    assert _git_head_sha(repo) == do_data["head_sha"]
    assert (repo / "app" / "helper.py").is_file()
    assert not Path(do_data["worktree_path"]).exists()

    # Active `tasks` hides merged SOLO-001; `tasks --all` shows it
    active_after = _parse_single_json_stdout(
        cli_runner.invoke(app, ["tasks", "--path", str(repo), "--json"]).stdout
    )
    assert [t["task_id"] for t in active_after["tasks"]] == ["SOLO-002"]
    all_after = _parse_single_json_stdout(
        cli_runner.invoke(app, ["tasks", "--all", "--path", str(repo), "--json"]).stdout
    )
    assert [t["task_id"] for t in all_after["tasks"]] == ["SOLO-001", "SOLO-002"]

    # 6. `do --no-verify` -> READY_UNVERIFIED -> requires `--accept-unverified` to merge
    fake_runner_2 = _FakeCodexRunner(
        files={"app/extra.py": "VALUE = 42\n"},
    )
    monkeypatch.setattr(
        solo_cli,
        "SoloTaskRunner",
        lambda st, **kw: real_ctor(
            st, coding_runner=fake_runner_2, review_runner=fake_runner_2, **kw
        ),
    )
    unver_res = cli_runner.invoke(
        app,
        [
            "do",
            "Add extra constant",
            "--no-verify",
            "--trust-repo",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert unver_res.exit_code == 0, unver_res.stdout
    unver_data = _parse_single_json_stdout(unver_res.stdout)
    assert unver_data["status"] == "ready_unverified"
    unver_id = unver_data["task_id"]

    blocked_merge = cli_runner.invoke(app, ["merge", unver_id, "--path", str(repo), "--json"])
    assert blocked_merge.exit_code == 1
    assert "--accept-unverified" in _parse_single_json_stdout(blocked_merge.stdout)["error"]

    ok_merge = cli_runner.invoke(
        app,
        ["merge", unver_id, "--accept-unverified", "--path", str(repo), "--json"],
    )
    assert ok_merge.exit_code == 0, ok_merge.stdout
    assert _parse_single_json_stdout(ok_merge.stdout)["status"] == "merged"


def test_solo_drop_active_lock_and_dirty_worktree_protection(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`drop` refuses running tasks and dirty worktrees unless `--force` is passed."""
    _isolate_solo_state(monkeypatch, tmp_path)
    repo = git_repo_factory(tmp_path / "drop-guard-repo")

    do_res = cli_runner.invoke(
        app,
        [
            "do",
            "Draft worktree to drop",
            "--agent",
            "mock",
            "--no-verify",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert do_res.exit_code == 0, do_res.stdout
    data = _parse_single_json_stdout(do_res.stdout)
    task_id = data["task_id"]
    wt_path = Path(data["worktree_path"])
    assert wt_path.is_dir()

    # 1. Refuses drop while per-task lock is held (even with --force)
    store = SoloStore(repo)
    with store.task_lock(task_id, mode="solo_run"):
        active_drop = cli_runner.invoke(
            app, ["drop", task_id, "--force", "--path", str(repo), "--json"]
        )
        assert active_drop.exit_code == 1
        active_err = _parse_single_json_stdout(active_drop.stdout)["error"]
        assert "active" in active_err.lower() or "lock" in active_err.lower()

    # 2. Manual uncommitted edit blocks `drop` without `--force`
    (wt_path / "MANUAL_EDIT.txt").write_text("do not lose me\n", encoding="utf-8")
    dirty_drop = cli_runner.invoke(app, ["drop", task_id, "--path", str(repo), "--json"])
    assert dirty_drop.exit_code == 1
    dirty_err = _parse_single_json_stdout(dirty_drop.stdout)["error"]
    assert "--force" in dirty_err

    # 3. `drop --force` discards cleanly
    forced_drop = cli_runner.invoke(
        app, ["drop", task_id, "--force", "--path", str(repo), "--json"]
    )
    assert forced_drop.exit_code == 0, forced_drop.stdout
    forced_data = _parse_single_json_stdout(forced_drop.stdout)
    assert forced_data["ok"] is True
    assert forced_data["status"] == "dropped"
    assert not wt_path.exists()


def test_solo_independent_stderr_heartbeat_json_purity_and_secret_redaction(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Heartbeat ticks independently on stderr with changed-file counts; stdout stays pure JSON."""
    _isolate_solo_state(monkeypatch, tmp_path)
    repo = git_repo_factory(tmp_path / "heartbeat-repo")

    slow_runner = _FakeCodexRunner(delay_sec=0.35, write_midway=True)
    real_ctor = SoloTaskRunner

    monkeypatch.setattr(solo_cli, "DEFAULT_HEARTBEAT_TICK_SEC", 0.05)
    monkeypatch.setattr(
        solo_cli,
        "SoloTaskRunner",
        lambda st, **kw: real_ctor(st, coding_runner=slow_runner, review_runner=slow_runner, **kw),
    )

    secret_token = "ghp_SoloSecretTok123456"
    verify_with_secret = f"TOKEN={secret_token} pytest -q"

    res = cli_runner.invoke(
        app,
        [
            "do",
            "Slow task with secret in verify cmd",
            "--agent",
            "codex",
            "--reviewer",
            "codex",
            "--verify",
            verify_with_secret,
            "--timeout",
            "120",
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert res.exit_code == 0, f"stdout={res.stdout}\nstderr={res.stderr}"

    # 1. stdout is strictly ONE valid JSON object with ZERO heartbeat lines or secrets
    data = _parse_single_json_stdout(res.stdout)
    assert data["ok"] is True
    assert data["status"] == "ready"
    assert secret_token not in res.stdout
    assert "[REDACTED]" in str(data["verify_cmd"])
    assert "[solo]" not in res.stdout

    # 2. stderr contains startup summary + multiple independent heartbeat ticks & changed count
    assert secret_token not in res.stderr
    assert "[REDACTED]" in res.stderr
    hb_lines = [line for line in res.stderr.splitlines() if line.startswith("[solo]")]
    assert len(hb_lines) >= 3, f"Expected independent heartbeat ticks on stderr, got: {hb_lines!r}"
    assert any("stage=coding" in line for line in hb_lines)
    assert any("changed=2 file(s)" in line for line in hb_lines)
    assert any("elapsed=" in line and "rem " in line for line in hb_lines)

    # 3. Verify heartbeat daemon thread is cleanly joined (not leaked)
    live_hb_threads = [
        t for t in threading.enumerate() if t.name == "forgecruise-solo-stderr-heartbeat"
    ]
    assert live_hb_threads == []

    # 4. Error path in `--json` mode also emits strictly one redacted JSON object on stdout
    bad_repo = tmp_path / "not-a-git-repo"
    bad_repo.mkdir()
    err_res = cli_runner.invoke(
        app,
        ["do", f"Goal mentioning {secret_token}", "--path", str(bad_repo), "--json"],
    )
    assert err_res.exit_code == 2
    err_data = _parse_single_json_stdout(err_res.stdout)
    assert err_data["ok"] is False
    assert secret_token not in err_res.stdout


def test_solo_signal_handler_wiring_and_worker_thread_safety() -> None:
    """Signal handlers wire `stop_event` on main thread, restore on exit, and no-op in threads."""
    orig_sigint = signal.getsignal(signal.SIGINT)
    orig_sigterm = signal.getsignal(signal.SIGTERM)
    stop_event = threading.Event()

    with solo_cli._install_stop_signal_handlers(stop_event):
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        assert handler is not orig_sigterm
        handler(signal.SIGTERM, None)
        assert stop_event.is_set()

    assert signal.getsignal(signal.SIGINT) is orig_sigint
    assert signal.getsignal(signal.SIGTERM) is orig_sigterm

    # Must not raise ValueError when invoked from a non-main thread
    worker_errors: list[BaseException] = []

    def _worker() -> None:
        try:
            with solo_cli._install_stop_signal_handlers(threading.Event()):
                pass
        except BaseException as exc:  # pragma: no cover - defensive assertion
            worker_errors.append(exc)

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=5.0)
    assert worker_errors == []


def test_solo_verification_receipt_preserves_bracketed_finding_severities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rich markup must not strip `[blocker]`/`[major]`/`[minor]`/`[nit]` in receipt panels."""
    record = SoloTaskRecord(
        task_id="SOLO-009",
        title="Fix edge cases",
        status=SoloTaskStatus.NEEDS_ATTENTION,
        goal_sha256="a" * 64,
        base_branch="main",
        base_sha="1" * 40,
        branch_name="fc/solo/SOLO-009",
        head_sha="2" * 40,
        coding_runner="codex",
        review_runner="codex",
        path_guard_status=SoloGateStatus.PASSED,
        existing_test_guard_status=SoloGateStatus.PASSED,
        review_status=SoloGateStatus.FAILED,
        verify_status=SoloGateStatus.PASSED,
        remaining_findings=[
            ReviewFinding(
                id="f1",
                run_id="SOLO-009",
                round_num=1,
                severity=FindingSeverity.BLOCKER,
                file_path="app/core.py",
                line=12,
                title="Null dereference",
            ),
            ReviewFinding(
                id="f2",
                run_id="SOLO-009",
                round_num=1,
                severity=FindingSeverity.MAJOR,
                file_path="app/core.py",
                line=27,
                title="Unescaped prompt brackets",
            ),
            ReviewFinding(
                id="f3",
                run_id="SOLO-009",
                round_num=1,
                severity=FindingSeverity.MINOR,
                file_path="app/utils.py",
                line=5,
                title="Minor cleanup",
            ),
            ReviewFinding(
                id="f4",
                run_id="SOLO-009",
                round_num=1,
                severity=FindingSeverity.NIT,
                file_path="app/utils.py",
                line=9,
                title="Style nit",
            ),
        ],
    )

    buf = StringIO()
    test_console = Console(file=buf, force_terminal=False, color_system=None, width=140)
    monkeypatch.setattr(solo_cli, "console", test_console)

    solo_cli._render_verification_receipt(record)
    rendered = buf.getvalue()

    assert "- [blocker] Null dereference (app/core.py:12)" in rendered
    assert "- [major] Unescaped prompt brackets (app/core.py:27)" in rendered
    assert "- [minor] Minor cleanup (app/utils.py:5)" in rendered
    assert "- [nit] Style nit (app/utils.py:9)" in rendered
