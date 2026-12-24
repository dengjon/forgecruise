"""Unit tests for `scripts/protected_branch_review.py` (all mocked, zero network/LLM calls)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from forgecruise.config import ProjectConfig
from forgecruise.models import FindingSeverity, ReviewFinding, ReviewRequest, ReviewResult

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "protected_branch_review.py"

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
NEWER_HEAD_SHA = "c" * 40

VALID_PR_BODY = """## Summary (ELI5)
Adds a local Council reviewer script for protected branches.

## Problem & Why
Engineers need local multi-seat review evidence before merging into protected branches.

## What Changed
- Added `scripts/protected_branch_review.py`.

## Performance
None, because this tool only runs locally on demand outside the runtime hot path.

## Risk & Rollback
- **Level:** Low
- **Blast Radius:** Standalone helper script only.
- **Rollback:** Revert the commit to remove the script cleanly.
"""


def _load_script_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("protected_branch_review", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["protected_branch_review"] = module
    spec.loader.exec_module(module)
    return module


pbr = _load_script_module()


def _green_checks() -> list[dict[str, Any]]:
    return [
        {
            "__typename": "CheckRun",
            "name": "Backend, Web Console & Repository Hygiene",
            "workflowName": "CI",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        },
        {
            "__typename": "CheckRun",
            "name": "Validate PR Description Sections",
            "workflowName": "PR Description",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        },
    ]


def _make_pr_payload(
    *,
    number: int = 49,
    title: str = "FEAT-049: Local Council PR reviewer",
    body: str = VALID_PR_BODY,
    base_ref: str = "main",
    head_ref: str = "fc/FEAT-049-council",
    base_oid: str = BASE_SHA,
    head_oid: str = HEAD_SHA,
    checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "body": body,
        "baseRefName": base_ref,
        "headRefName": head_ref,
        "baseRefOid": base_oid,
        "headRefOid": head_oid,
        "url": f"https://github.com/org/forgecruise/pull/{number}",
        "state": "OPEN",
        "statusCheckRollup": _green_checks() if checks is None else checks,
    }


def _completed(
    argv: list[str], *, returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=argv, returncode=returncode, stdout=stdout, stderr=stderr
    )


class FakeSubprocessRouter:
    """Deterministic fake router for `git` and `gh` subprocess calls."""

    def __init__(
        self,
        *,
        repo_root: Path,
        pr_payload: dict[str, Any],
        fresh_head_oid: str | None = None,
        fresh_checks: list[dict[str, Any]] | None = None,
        worktree_head_oid: str | None = None,
        diff_text: str = "diff --git a/scripts/x.py b/scripts/x.py\n+print('ok')\n",
        changed_files: list[str] | None = None,
        status_before: str = "",
        status_after: str = "",
        auth_login: str = "reviewer-bot",
        comments_raw: str = "[]",
        write_untrusted_config_in_worktree: bool = False,
    ) -> None:
        self.repo_root = repo_root
        self.pr_payload = pr_payload
        self.fresh_head_oid = fresh_head_oid or str(pr_payload["headRefOid"])
        self.fresh_checks = (
            list(pr_payload.get("statusCheckRollup", []))
            if fresh_checks is None
            else list(fresh_checks)
        )
        self.worktree_head_oid = worktree_head_oid or str(pr_payload["headRefOid"])
        self.diff_text = diff_text
        self.changed_files = ["scripts/x.py"] if changed_files is None else list(changed_files)
        self.status_before = status_before
        self.status_after = status_after
        self.auth_login = auth_login
        self.comments_raw = comments_raw
        self.write_untrusted_config_in_worktree = write_untrusted_config_in_worktree

        self.calls: list[tuple[list[str], str | None]] = []
        self.git_calls: list[list[str]] = []
        self.gh_calls: list[tuple[list[str], str | None]] = []
        self._status_call_count = 0
        self.worktree_removed_paths: list[str] = []

    def __call__(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        input: str | None = None,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        _ = (cwd, env, timeout)
        cmd = list(argv)
        self.calls.append((cmd, input))
        exe = Path(cmd[0]).name

        if exe == "git":
            self.git_calls.append(cmd)
            return self._handle_git(cmd)
        if exe == "gh":
            self.gh_calls.append((cmd, input))
            return self._handle_gh(cmd, input)
        raise AssertionError(f"Unexpected executable invoked: {cmd}")

    def _handle_git(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        # Strip leading `-c key=val` pairs to inspect git subcommand.
        idx = 1
        while idx + 1 < len(cmd) and cmd[idx] == "-c":
            idx += 2
        sub = cmd[idx:]
        if sub[:2] == ["rev-parse", "--show-toplevel"]:
            return _completed(cmd, stdout=f"{self.repo_root}\n")
        if sub[:2] == ["fetch", "--no-tags"]:
            return _completed(cmd, stdout="")
        if sub[:2] == ["rev-parse", "--verify"]:
            target = sub[2]
            sha = target.split("^", 1)[0]
            if sha == "FETCH_HEAD":
                sha = str(self.pr_payload.get("baseRefOid") or BASE_SHA)
            return _completed(cmd, stdout=f"{sha}\n")
        if sub[:3] == ["worktree", "add", "--detach"]:
            wt_dir = Path(sub[3])
            wt_dir.mkdir(parents=True, exist_ok=True)
            if self.write_untrusted_config_in_worktree:
                cfg_dir = wt_dir / ".forgecruise"
                cfg_dir.mkdir(parents=True, exist_ok=True)
                (cfg_dir / "config.yaml").write_text(
                    "protected_branches:\n  - never-match-branch\n", encoding="utf-8"
                )
            return _completed(cmd, stdout="")
        if sub[:2] == ["rev-parse", "HEAD"]:
            return _completed(cmd, stdout=f"{self.worktree_head_oid}\n")
        if sub[:2] == ["diff", "--no-ext-diff"]:
            return _completed(cmd, stdout=self.diff_text)
        if sub[:2] == ["diff", "--name-only"]:
            return _completed(cmd, stdout="\n".join(self.changed_files) + "\n")
        if sub[:2] == ["status", "--porcelain"]:
            self._status_call_count += 1
            out = self.status_before if self._status_call_count == 1 else self.status_after
            return _completed(cmd, stdout=out)
        if sub[:3] == ["worktree", "remove", "--force"]:
            self.worktree_removed_paths.append(sub[3])
            return _completed(cmd, stdout="")
        raise AssertionError(f"Unhandled git command: {cmd}")

    def _handle_gh(
        self, cmd: list[str], stdin_text: str | None
    ) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["pr", "view"]:
            fields = cmd[cmd.index("--json") + 1]
            if fields == pbr.PR_VIEW_FIELDS:
                return _completed(cmd, stdout=json.dumps(self.pr_payload))
            if fields == pbr.PR_FRESH_CHECK_FIELDS:
                return _completed(
                    cmd,
                    stdout=json.dumps(
                        {
                            "headRefOid": self.fresh_head_oid,
                            "statusCheckRollup": self.fresh_checks,
                        }
                    ),
                )
            raise AssertionError(f"Unexpected gh pr view fields: {fields}")
        if cmd[1:4] == ["api", "user", "--jq"]:
            return _completed(cmd, stdout=f"{self.auth_login}\n")
        if cmd[1:3] == ["api", "--paginate"] and cmd[3].endswith("/comments"):
            return _completed(cmd, stdout=self.comments_raw)
        if cmd[1:4] == ["api", "--method", "PATCH"]:
            assert stdin_text is not None
            return _completed(cmd, stdout=json.dumps({"id": 777}))
        if cmd[1:4] == ["api", "--method", "POST"]:
            assert stdin_text is not None
            return _completed(cmd, stdout=json.dumps({"id": 888}))
        raise AssertionError(f"Unhandled gh command: {cmd}")


def _fake_which(available: set[str]):
    def _which(name: str) -> str | None:
        if name in available:
            return f"/usr/bin/{name}"
        return None

    return _which


def _clean_runner_factory(
    *,
    findings_by_seat: dict[str, list[ReviewFinding]] | None = None,
    error_seats: set[str] | None = None,
    recorded_assignments: list[tuple[str, str, ReviewRequest]] | None = None,
    barrier: threading.Barrier | None = None,
):
    lock = threading.Lock()
    findings_map = findings_by_seat or {}
    errors = error_seats or set()

    class _FakeRunner:
        def __init__(self, runner_name: str) -> None:
            self.runner_name = runner_name

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            seat_id = request.run_id.split("-seat-", 1)[1].split("-", 1)[1]
            if recorded_assignments is not None:
                with lock:
                    recorded_assignments.append((seat_id, self.runner_name, request))
            if barrier is not None:
                barrier.wait(timeout=5.0)
            if seat_id in errors:
                raise RuntimeError(f"Simulated seat failure for {seat_id}")
            return ReviewResult(
                summary=f"{seat_id} review complete",
                findings=list(findings_map.get(seat_id, [])),
                duration_ms=42,
            )

    def _factory(runner_name: str, bin_path: str, timeout_sec: int) -> Any:
        _ = (bin_path, timeout_sec)
        return _FakeRunner(runner_name)

    return _factory


# ----------------------------------------------------------------------
# CLI Bounds & Protected-Branch Guard Tests
# ----------------------------------------------------------------------


def test_cli_seats_bounds_and_default() -> None:
    parser = pbr.build_arg_parser()

    default_args = parser.parse_args(["--pr", "49"])
    assert default_args.pr == 49
    assert default_args.seats == 3
    assert default_args.dry_run is False

    for valid_seats in (1, 2, 3, 4, 5):
        parsed = parser.parse_args(["--pr", "7", "--seats", str(valid_seats), "--dry-run"])
        assert parsed.seats == valid_seats
        assert parsed.dry_run is True

    for invalid_seats in ("0", "6", "-1", "abc"):
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["--pr", "49", "--seats", invalid_seats])
        assert exc_info.value.code == 2

    for invalid_pr in ("0", "-3", "nope"):
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["--pr", invalid_pr])
        assert exc_info.value.code == 2


def test_seat_catalog_has_five_orthogonal_charters_in_order() -> None:
    assert [c.seat_id for c in pbr.SEAT_CATALOG] == [
        "correctness",
        "security_invariants",
        "tests_regression",
        "api_compatibility",
        "maintainability_scope",
    ]


@pytest.mark.parametrize("branch", ["main", "master", "release/1.2"])
def test_protected_branches_accepted_via_trusted_config(tmp_path: Path, branch: str) -> None:
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(base_ref=branch),
        write_untrusted_config_in_worktree=True,
    )
    exit_code, report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=3,
        dry_run=True,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex", "agy"}),
        runner_factory=_clean_runner_factory(),
    )
    assert exit_code == 0
    assert "`READY_TO_MERGE`" in report
    assert f"`{branch}` (protected)" in report


def test_unprotected_branch_rejected_with_exit_2(tmp_path: Path) -> None:
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(base_ref="feat/x"),
    )
    with pytest.raises(pbr.ReviewToolError) as exc_info:
        pbr.run_protected_branch_review(
            pr_number=49,
            seats=3,
            dry_run=True,
            cwd=tmp_path,
            project_config=ProjectConfig(),
            run_fn=router,
            which_fn=_fake_which({"git", "gh", "codex", "agy"}),
            runner_factory=_clean_runner_factory(),
        )
    assert exc_info.value.exit_code == 2
    assert "feat/x" in str(exc_info.value)


def test_no_reviewer_cli_installed_exits_2(tmp_path: Path) -> None:
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(base_ref="main"),
    )
    with pytest.raises(pbr.ReviewToolError) as exc_info:
        pbr.run_protected_branch_review(
            pr_number=49,
            seats=3,
            dry_run=True,
            cwd=tmp_path,
            project_config=ProjectConfig(),
            run_fn=router,
            which_fn=_fake_which({"git", "gh"}),
            runner_factory=_clean_runner_factory(),
        )
    assert exc_info.value.exit_code == 2


def test_trusted_config_fallback_never_reads_untrusted_pr_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise_config_error(_path: Path) -> Any:
        raise pbr.ConfigError("no workspace")

    monkeypatch.setattr(pbr, "resolve_workspace", _raise_config_error)
    cfg = pbr.load_trusted_project_config(tmp_path)
    assert cfg.is_protected_branch("main")
    assert cfg.is_protected_branch("master")
    assert cfg.is_protected_branch("release/2.0")
    assert not cfg.is_protected_branch("feat/x")


# ----------------------------------------------------------------------
# Pinned Detached Checkout, Hooks Hygiene & Stale-Head Refusal Tests
# ----------------------------------------------------------------------


def test_all_git_commands_disable_hooks_and_cleanup_worktree(tmp_path: Path) -> None:
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(base_ref="main"),
    )
    exit_code, _report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=2,
        dry_run=True,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex"}),
        runner_factory=_clean_runner_factory(),
    )
    assert exit_code == 0
    assert router.git_calls, "Expected git commands to be invoked"
    for cmd in router.git_calls:
        assert cmd[1:3] == ["-c", "core.hooksPath=/dev/null"], f"Missing hooks guard: {cmd}"
    # Never invoke `gh pr diff` (always diff directly from the pinned checkout).
    assert not any(cmd[1:3] == ["pr", "diff"] for cmd, _ in router.gh_calls)
    assert len(router.worktree_removed_paths) == 1


def test_pinned_checkout_sha_mismatch_aborts_and_cleans_up(tmp_path: Path) -> None:
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(head_oid=HEAD_SHA),
        worktree_head_oid=NEWER_HEAD_SHA,
    )
    with pytest.raises(pbr.StaleHeadError) as exc_info:
        pbr.run_protected_branch_review(
            pr_number=49,
            seats=3,
            dry_run=False,
            cwd=tmp_path,
            project_config=ProjectConfig(),
            run_fn=router,
            which_fn=_fake_which({"git", "gh", "codex"}),
            runner_factory=_clean_runner_factory(),
        )
    assert exc_info.value.exit_code == pbr.EXIT_STALE_HEAD
    assert len(router.worktree_removed_paths) == 1


def test_stale_head_refused_before_comment_publication(tmp_path: Path) -> None:
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(head_oid=HEAD_SHA),
        fresh_head_oid=NEWER_HEAD_SHA,
    )
    with pytest.raises(pbr.StaleHeadError) as exc_info:
        pbr.run_protected_branch_review(
            pr_number=49,
            seats=3,
            dry_run=False,
            cwd=tmp_path,
            project_config=ProjectConfig(),
            run_fn=router,
            which_fn=_fake_which({"git", "gh", "codex", "agy"}),
            runner_factory=_clean_runner_factory(),
        )
    assert exc_info.value.exit_code == pbr.EXIT_STALE_HEAD
    # Must NOT post or patch any PR comment when head SHA advanced.
    assert not any(
        cmd[1:4] in (["api", "--method", "POST"], ["api", "--method", "PATCH"])
        for cmd, _ in router.gh_calls
    )


def test_worktree_mutation_triggers_read_only_violation_verdict(tmp_path: Path) -> None:
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(),
        status_before="",
        status_after="?? leaked.tmp\n",
    )
    exit_code, report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=2,
        dry_run=True,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex"}),
        runner_factory=_clean_runner_factory(),
    )
    assert exit_code == 0
    assert "`DO_NOT_MERGE_RECOMMENDED`" in report
    assert "Read-only integrity violation" in report


# ----------------------------------------------------------------------
# Parallel Execution, Seat Alternation, Failure & CI Incomplete Tests
# ----------------------------------------------------------------------


def test_parallel_execution_alternates_codex_and_antigravity_with_zero_lessons(
    tmp_path: Path,
) -> None:
    assignments: list[tuple[str, str, ReviewRequest]] = []
    barrier = threading.Barrier(5)
    router = FakeSubprocessRouter(repo_root=tmp_path, pr_payload=_make_pr_payload())

    exit_code, report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=5,
        dry_run=True,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex", "agy"}),
        runner_factory=_clean_runner_factory(
            recorded_assignments=assignments,
            barrier=barrier,
        ),
    )
    assert exit_code == 0
    assert "`READY_TO_MERGE`" in report
    by_seat = {seat_id: runner_name for seat_id, runner_name, _ in assignments}
    assert by_seat == {
        "correctness": "codex",
        "security_invariants": "antigravity",
        "tests_regression": "codex",
        "api_compatibility": "antigravity",
        "maintainability_scope": "codex",
    }
    # Confirm ReviewRequest contains no lessons field and pins the reviewed SHA.
    for _seat_id, _runner, req in assignments:
        assert req.head_sha == HEAD_SHA
        assert req.base_sha == BASE_SHA
        assert not hasattr(req, "lessons")


def test_partial_seat_failure_yields_incomplete_without_crashing_siblings(tmp_path: Path) -> None:
    assignments: list[tuple[str, str, ReviewRequest]] = []
    router = FakeSubprocessRouter(repo_root=tmp_path, pr_payload=_make_pr_payload())

    exit_code, report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=3,
        dry_run=True,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "agy"}),
        runner_factory=_clean_runner_factory(
            error_seats={"security_invariants"},
            recorded_assignments=assignments,
        ),
    )
    assert exit_code == 0
    assert len(assignments) == 3
    assert all(runner == "antigravity" for _, runner, _ in assignments)
    assert "`INCOMPLETE`" in report
    assert "2/3 succeeded" in report
    assert "Simulated seat failure for security_invariants" in report


@pytest.mark.parametrize(
    "checks",
    [
        [],
        [
            {
                "name": "Backend, Web Console & Repository Hygiene",
                "workflowName": "CI",
                "status": "IN_PROGRESS",
                "conclusion": "",
            },
            {
                "name": "Validate PR Description Sections",
                "workflowName": "PR Description",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
            },
        ],
        [
            # Only PR Description reported; CI missing -> INCOMPLETE
            {
                "name": "Validate PR Description Sections",
                "workflowName": "PR Description",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
            },
        ],
    ],
)
def test_missing_or_pending_ci_yields_incomplete(
    tmp_path: Path, checks: list[dict[str, Any]]
) -> None:
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(checks=checks),
        fresh_checks=checks,
    )
    exit_code, report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=2,
        dry_run=True,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex"}),
        runner_factory=_clean_runner_factory(),
    )
    assert exit_code == 0
    assert "`INCOMPLETE`" in report


def test_failed_ci_check_yields_do_not_merge_recommended(tmp_path: Path) -> None:
    failed_checks = [
        {
            "name": "Backend, Web Console & Repository Hygiene",
            "workflowName": "CI",
            "status": "COMPLETED",
            "conclusion": "FAILURE",
        },
        {
            "name": "Validate PR Description Sections",
            "workflowName": "PR Description",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        },
    ]
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(checks=failed_checks),
        fresh_checks=failed_checks,
    )
    exit_code, report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=2,
        dry_run=True,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex"}),
        runner_factory=_clean_runner_factory(),
    )
    assert exit_code == 0
    assert "`DO_NOT_MERGE_RECOMMENDED`" in report


# ----------------------------------------------------------------------
# Severity Semantics, Dedupe, Evidence Downgrade & Hygiene Tests
# ----------------------------------------------------------------------


@pytest.mark.parametrize("severity", [FindingSeverity.BLOCKER, FindingSeverity.MAJOR])
def test_blocker_and_major_findings_block_merge_with_advisory_exit_0(
    tmp_path: Path, severity: FindingSeverity
) -> None:
    assert severity.blocks_merge is True
    finding = ReviewFinding(
        id="seat-1-f1",
        run_id="pr-49-seat-1-correctness",
        round_num=0,
        severity=severity,
        category="correctness",
        file_path="scripts/x.py",
        line=12,
        title="Race condition on lock release",
        detail="Lock is released before state flush completes.",
        evidence_trace="scripts/x.py:12 -> flush runs outside lock -> torn write",
    )
    router = FakeSubprocessRouter(repo_root=tmp_path, pr_payload=_make_pr_payload())
    exit_code, report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=2,
        dry_run=True,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex", "agy"}),
        runner_factory=_clean_runner_factory(findings_by_seat={"correctness": [finding]}),
    )
    assert exit_code == 0
    assert "`DO_NOT_MERGE_RECOMMENDED`" in report
    assert f"**[{severity.value.upper()}]**" in report


def test_dedupe_and_evidence_downgrade_reused_from_forgecruise_review(tmp_path: Path) -> None:
    # Two seats report the same MAJOR defect with NO evidence_trace and NO line number.
    # 1) `merge_and_dedupe_shard_findings` collapses them to 1 finding.
    # 2) `enforce_evidence_requirement` downgrades it to MINOR (non-blocking).
    dup_a = ReviewFinding(
        id="s1-f1",
        run_id="pr-49-seat-1-correctness",
        round_num=0,
        severity=FindingSeverity.MAJOR,
        category="correctness",
        file_path="scripts/x.py",
        line=None,
        title="Missing null check on payload",
        detail="Speculative null check.",
        evidence_trace="",
    )
    dup_b = ReviewFinding(
        id="s2-f1",
        run_id="pr-49-seat-2-security_invariants",
        round_num=0,
        severity=FindingSeverity.MAJOR,
        category="correctness",
        file_path="scripts/x.py",
        line=None,
        title="Missing null check on payload",
        detail="Same speculative null check.",
        evidence_trace="",
    )
    router = FakeSubprocessRouter(repo_root=tmp_path, pr_payload=_make_pr_payload())
    exit_code, report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=2,
        dry_run=True,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex", "agy"}),
        runner_factory=_clean_runner_factory(
            findings_by_seat={
                "correctness": [dup_a],
                "security_invariants": [dup_b],
            }
        ),
    )
    assert exit_code == 0
    assert "`READY_TO_MERGE`" in report
    assert report.count("Missing null check on payload") == 1
    assert "downgraded from `major`" in report


def test_hygiene_violations_and_api_schema_warning(tmp_path: Path) -> None:
    for forbidden_path in (
        ".forgecruise/config.yaml",
        ".forgecruise/state/runtime.db",
        "specs/active/FEAT-001/spec.md",
        "certs/bot.pem",
        "certs/private.key",
    ):
        res = pbr.run_hygiene_checks([forbidden_path])
        assert res.violations, f"Expected hygiene violation for {forbidden_path}"

    api_warn = pbr.run_hygiene_checks(["forgecruise/api/routes.py"])
    assert not api_warn.violations
    assert len(api_warn.warnings) == 1

    api_synced = pbr.run_hygiene_checks(["forgecruise/api/routes.py", "web/src/api/schema.d.ts"])
    assert not api_synced.violations
    assert not api_synced.warnings

    # End-to-end API/schema warning without blocking failures yields INCOMPLETE.
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(),
        changed_files=["forgecruise/api/routes.py"],
    )
    exit_code, report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=1,
        dry_run=True,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex"}),
        runner_factory=_clean_runner_factory(),
    )
    assert exit_code == 0
    assert "`INCOMPLETE`" in report
    assert "web/src/api/schema.d.ts" in report


def test_invalid_pr_description_yields_do_not_merge_recommended(tmp_path: Path) -> None:
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(body="WIP"),
    )
    exit_code, report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=1,
        dry_run=True,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex"}),
        runner_factory=_clean_runner_factory(),
    )
    assert exit_code == 0
    assert "`DO_NOT_MERGE_RECOMMENDED`" in report
    assert "PR description validation failed" in report


# ----------------------------------------------------------------------
# PR Comment Upsert Ownership Guard, Pagination & Redaction Tests
# ----------------------------------------------------------------------


def test_comment_upsert_ignores_spoofed_marker_and_posts_new_comment(tmp_path: Path) -> None:
    marker = pbr.comment_marker_for_sha(HEAD_SHA)
    spoofed_pages = json.dumps(
        [
            {
                "id": 101,
                "user": {"login": "evil-commenter"},
                "body": f"{marker}\nSpoofed comment",
            }
        ]
    )
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(),
        auth_login="trusted-engineer",
        comments_raw=spoofed_pages,
    )
    exit_code, _report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=1,
        dry_run=False,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex"}),
        runner_factory=_clean_runner_factory(),
    )
    assert exit_code == 0
    patch_calls = [cmd for cmd, _ in router.gh_calls if cmd[1:4] == ["api", "--method", "PATCH"]]
    post_calls = [
        (cmd, body) for cmd, body in router.gh_calls if cmd[1:4] == ["api", "--method", "POST"]
    ]
    assert not patch_calls, "Must not PATCH a comment authored by a different login"
    assert len(post_calls) == 1
    assert post_calls[0][0][4] == "repos/{owner}/{repo}/issues/49/comments"
    assert marker in json.loads(post_calls[0][1] or "{}")["body"]


def test_comment_upsert_updates_own_marker_across_paginated_json_arrays(tmp_path: Path) -> None:
    marker = pbr.comment_marker_for_sha(HEAD_SHA)
    old_marker = pbr.comment_marker_for_sha("9" * 40)
    # Concatenate two JSON arrays exactly as `gh api --paginate` emits across pages.
    paginated_stdout = (
        json.dumps(
            [
                {
                    "id": 201,
                    "user": {"login": "trusted-engineer"},
                    "body": f"{old_marker}\nOlder commit review",
                },
                {
                    "id": 202,
                    "user": {"login": "other-user"},
                    "body": f"{marker}\nSpoofed on page 1",
                },
            ]
        )
        + "\n"
        + json.dumps(
            [
                {
                    "id": 305,
                    "user": {"login": "Trusted-Engineer"},
                    "body": f"{marker}\nPrevious advisory run",
                }
            ]
        )
    )
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(),
        auth_login="trusted-engineer",
        comments_raw=paginated_stdout,
    )
    exit_code, _report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=1,
        dry_run=False,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex"}),
        runner_factory=_clean_runner_factory(),
    )
    assert exit_code == 0
    patch_calls = [
        (cmd, body) for cmd, body in router.gh_calls if cmd[1:4] == ["api", "--method", "PATCH"]
    ]
    post_calls = [cmd for cmd, _ in router.gh_calls if cmd[1:4] == ["api", "--method", "POST"]]
    assert not post_calls
    assert len(patch_calls) == 1
    assert patch_calls[0][0][4] == "repos/{owner}/{repo}/issues/comments/305"


def test_report_redacts_secrets_in_dry_run_and_published_comment(tmp_path: Path) -> None:
    # Construct synthetic secret tokens dynamically so repo hygiene secret scanners stay clean.
    fake_gh_token = "ghp_" + ("x" * 24)
    fake_url_cred = "https://alice:supersecret" + "@example.com/org/repo.git"
    leaked_finding = ReviewFinding(
        id="s1-f1",
        run_id="pr-49-seat-1-correctness",
        round_num=0,
        severity=FindingSeverity.MINOR,
        category="security",
        file_path="scripts/x.py",
        line=4,
        title=f"Avoid logging {fake_gh_token}",
        detail=f"Remote {fake_url_cred} was echoed in debug log.",
    )
    router = FakeSubprocessRouter(
        repo_root=tmp_path,
        pr_payload=_make_pr_payload(title=f"Fix auth {fake_gh_token}"),
        auth_login="trusted-engineer",
        comments_raw="[]",
    )
    exit_code, report = pbr.run_protected_branch_review(
        pr_number=49,
        seats=1,
        dry_run=False,
        cwd=tmp_path,
        project_config=ProjectConfig(),
        run_fn=router,
        which_fn=_fake_which({"git", "gh", "codex"}),
        runner_factory=_clean_runner_factory(findings_by_seat={"correctness": [leaked_finding]}),
    )
    assert exit_code == 0
    assert fake_gh_token not in report
    assert "supersecret" not in report
    assert "[REDACTED]" in report

    post_calls = [
        (cmd, body) for cmd, body in router.gh_calls if cmd[1:4] == ["api", "--method", "POST"]
    ]
    assert len(post_calls) == 1
    posted_body = json.loads(post_calls[0][1] or "{}")["body"]
    assert fake_gh_token not in posted_body
    assert "supersecret" not in posted_body
    assert "[REDACTED]" in posted_body


def test_parse_paginated_json_arrays_handles_concatenated_and_empty_pages() -> None:
    assert pbr.parse_paginated_json_arrays("") == []
    assert pbr.parse_paginated_json_arrays("[]") == []
    concat = json.dumps([{"id": 1}]) + json.dumps([{"id": 2}, {"id": 3}])
    assert [item["id"] for item in pbr.parse_paginated_json_arrays(concat)] == [1, 2, 3]
    with pytest.raises(pbr.ReviewToolError):
        pbr.parse_paginated_json_arrays("{bad json")


def test_main_cli_exit_codes_and_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _fake_ok(**kwargs: Any) -> tuple[int, str]:
        assert kwargs["pr_number"] == 49
        assert kwargs["seats"] == 3
        assert kwargs["dry_run"] is True
        return 0, "## Report\n`DO_NOT_MERGE_RECOMMENDED`\n"

    monkeypatch.setattr(pbr, "run_protected_branch_review", _fake_ok)
    assert pbr.main(["--pr", "49", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "`DO_NOT_MERGE_RECOMMENDED`" in captured.out

    def _fake_gate_err(**_kwargs: Any) -> tuple[int, str]:
        raise pbr.ReviewToolError("not protected", exit_code=2)

    monkeypatch.setattr(pbr, "run_protected_branch_review", _fake_gate_err)
    assert pbr.main(["--pr", "49", "--dry-run"]) == 2
    assert "not protected" in capsys.readouterr().err
