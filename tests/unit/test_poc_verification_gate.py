"""Unit tests for the FEAT-015 ephemeral sandbox PoC verification gate ('No Repro, No Block')."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
from forgecruise.config import ReviewPolicyConfig
from forgecruise.models import (
    CodingRequest,
    CommandExecutionResult,
    FindingDisposition,
    FindingSeverity,
    FindingVerificationVerdict,
    PocGateMode,
    PocInconclusivePolicy,
    PocProposal,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.review import (
    ReadOnlyReviewViolationError,
    ReviewOrchestrator,
    apply_poc_outcome,
    classify_poc_execution,
    resolve_poc_test_command,
    select_poc_eligible_findings,
)
from forgecruise.runners.antigravity import POC_GENERATION_JSON_SCHEMA, AntigravityRunner
from forgecruise.runners.codex import (
    CodexRunner,
    RunnerExecutionError,
    build_coding_prompt,
    build_review_prompt,
)
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError, validate_poc_rel_test_path


def _sample_spec(review_timeout_sec: int | None = None) -> SpecContract:
    return SpecContract(
        id="FEAT-015",
        slug="poc-verification-gate",
        title="Add ephemeral sandbox PoC-test verification gate",
        kind=SpecKind.FEAT,
        status=SpecStatus.ACTIVE,
        target_branch="main",
        allowed_paths=["app/"],
        review_timeout_sec=review_timeout_sec,
        body_markdown="## Goal\nVerify blocking review findings via isolated PoC tests.\n",
    )


def _make_finding(
    *,
    fid: str = "run-001-r0-f1",
    round_num: int = 0,
    severity: FindingSeverity = FindingSeverity.MAJOR,
    category: str = "correctness",
    file_path: str | None = "app/calc.py",
    line: int | None = 2,
    title: str = "Off-by-one bug in calc",
    detail: str = "Returns wrong sum.",
    poc_status: str | None = None,
    poc_test_excerpt: str = "",
) -> ReviewFinding:
    return ReviewFinding(
        id=fid,
        run_id="run-001",
        round_num=round_num,
        severity=severity,
        category=category,
        file_path=file_path,
        line=line,
        title=title,
        detail=detail,
        poc_status=poc_status,  # type: ignore[arg-type]
        poc_test_excerpt=poc_test_excerpt,
    )


# ----------------------------------------------------------------------
# Ephemeral Sandbox Execution & Security Hygiene
# ----------------------------------------------------------------------


def test_validate_poc_rel_test_path_rejects_traversal_git_and_absolute() -> None:
    norm, parts = validate_poc_rel_test_path("tests/unit/test_poc.py")
    assert norm == "tests/unit/test_poc.py"
    assert parts == ["tests", "unit", "test_poc.py"]

    norm_dot, _ = validate_poc_rel_test_path("./tests/test_poc.py")
    assert norm_dot == "tests/test_poc.py"

    for bad_path in (
        "",
        "   ",
        "/tmp/test_poc.py",
        "../escape.py",
        "tests/../../escape.py",
        ".git/hooks/pre-commit",
        "sub/.git/config",
        ".GIT/HEAD",
        "tests\\win_path.py",
        "C:tests/foo.py",
        "tests/dir/",
        "tests//double.py",
        "tests/./dot.py",
        "tests/bad\x00name.py",
    ):
        with pytest.raises(WorkspaceError):
            validate_poc_rel_test_path(bad_path)


def test_run_ephemeral_poc_test_isolates_cleans_up_scrubs_env_and_disables_hooks(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        state_dir=state_dir,
        prepend_worktree_pythonpath=True,
    )
    wt_path, _base_sha = sandbox.prepare_worktree("FEAT-015", "fc/FEAT-015-poc", "main")
    (wt_path / "app").mkdir(parents=True, exist_ok=True)
    (wt_path / "app" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    head_sha = sandbox.commit_all(wt_path, "feat: add calc")

    # Install a hostile post-checkout hook in the repo to verify hooks are disabled
    hook_marker = tmp_path / "hook-executed.txt"
    hook_file = temp_repo / ".git" / "hooks" / "post-checkout"
    hook_file.write_text(
        f"#!/bin/sh\necho pwned > {hook_marker}\n",
        encoding="utf-8",
    )
    hook_file.chmod(hook_file.stat().st_mode | stat.S_IXUSR)

    # Plant sensitive environment variables to confirm they are stripped inside scratch worktree
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_should_not_leak")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-should-not-leak")

    before_snap = sandbox.snapshot_worktree_state(wt_path)

    # 1. Failing reproducer (exit 1) proves defect on unfixed code
    fail_res = sandbox.run_ephemeral_poc_test(
        wt_path,
        head_sha,
        rel_test_path="tests/test_poc_calc.py",
        test_content=(
            "import os\n"
            "from app.calc import add\n\n"
            "def test_add_repro():\n"
            "    assert 'GITHUB_TOKEN' not in os.environ\n"
            "    assert 'OPENAI_API_KEY' not in os.environ\n"
            "    assert add(2, 3) == 5\n"
        ),
        test_cmd="pytest -q tests/test_poc_calc.py",
        timeout_sec=30,
    )
    assert fail_res.exit_code == 1
    assert "assert -1 == 5" in fail_res.combined_output
    assert not hook_marker.exists()
    assert not (wt_path / "tests" / "test_poc_calc.py").exists()
    assert sandbox.snapshot_worktree_state(wt_path) == before_snap

    # 2. Passing reproducer (exit 0) refutes false claim
    pass_res = sandbox.run_ephemeral_poc_test(
        wt_path,
        head_sha,
        rel_test_path="tests/test_poc_pass.py",
        test_content=(
            "from app.calc import add\n\ndef test_subtract_works():\n    assert add(5, 3) == 2\n"
        ),
        test_cmd="pytest -q tests/test_poc_pass.py",
        timeout_sec=30,
    )
    assert pass_res.exit_code == 0
    assert sandbox.snapshot_worktree_state(wt_path) == before_snap

    # 3. Hard timeout returns deterministic exit 124 and cleans up scratch worktree
    timeout_res = sandbox.run_ephemeral_poc_test(
        wt_path,
        head_sha,
        rel_test_path="tests/test_poc_slow.py",
        test_content=("import time\n\ndef test_slow():\n    time.sleep(10)\n"),
        test_cmd="pytest -q tests/test_poc_slow.py",
        timeout_sec=1,
    )
    assert timeout_res.exit_code == 124
    assert "timed out" in timeout_res.stderr.lower()
    assert sandbox.snapshot_worktree_state(wt_path) == before_snap

    # Scratch directory must have zero leftover worktrees
    scratch_root = state_dir / "poc-scratch"
    assert scratch_root.is_dir()
    assert list(scratch_root.iterdir()) == []


def test_run_ephemeral_poc_test_blocks_symlink_escape_and_cleans_up(
    temp_repo: Path, tmp_path: Path
) -> None:
    state_dir = tmp_path / "state"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=["tests/"], state_dir=state_dir)
    wt_path, _ = sandbox.prepare_worktree("FEAT-015", "fc/FEAT-015-symlink", "main")
    os.symlink(outside_dir, wt_path / "escape_link")
    head_sha = sandbox.commit_all(wt_path, "test: add symlink")

    with pytest.raises(WorkspaceError, match="symlink"):
        sandbox.run_ephemeral_poc_test(
            wt_path,
            head_sha,
            rel_test_path="escape_link/poc.py",
            test_content="assert False\n",
            test_cmd="pytest -q escape_link/poc.py",
            timeout_sec=15,
        )

    assert not (outside_dir / "poc.py").exists()
    assert list((state_dir / "poc-scratch").iterdir()) == []


# ----------------------------------------------------------------------
# Deterministic Selection, Classification, Command Resolution & Policy
# ----------------------------------------------------------------------


def test_select_poc_eligible_findings_respects_mode_globs_categories_and_cap() -> None:
    findings = [
        _make_finding(
            fid="f1",
            severity=FindingSeverity.MAJOR,
            category="correctness",
            file_path="forgecruise/engine.py",
        ),
        _make_finding(
            fid="f2",
            severity=FindingSeverity.BLOCKER,
            category="security",
            file_path="forgecruise/workspace.py",
        ),
        _make_finding(
            fid="f3",
            severity=FindingSeverity.MAJOR,
            category="style",
            file_path="forgecruise/engine.py",
        ),
        _make_finding(
            fid="f4",
            severity=FindingSeverity.MINOR,
            category="correctness",
            file_path="forgecruise/engine.py",
        ),
        _make_finding(
            fid="f5",
            severity=FindingSeverity.MAJOR,
            category="boundary",
            file_path="docs/workflow.md",
        ),
        _make_finding(
            fid="f6",
            severity=FindingSeverity.MAJOR,
            category="correctness",
            file_path=None,
        ),
    ]

    assert select_poc_eligible_findings(findings, ReviewPolicyConfig()) == []

    core_policy = ReviewPolicyConfig(
        poc_gate_mode=PocGateMode.CORE_PATHS,
        poc_path_globs=["forgecruise/**"],
        poc_categories=["correctness", "security", "boundary"],
        poc_max_findings_per_round=2,
    )
    selected_core = select_poc_eligible_findings(findings, core_policy)
    # BLOCKER prioritized ahead of MAJOR; style, minor, non-core docs, and fileless excluded
    assert [f.id for f in selected_core] == ["f2", "f1"]

    blocking_policy = ReviewPolicyConfig(
        poc_gate_mode=PocGateMode.BLOCKING_ONLY,
        poc_categories=["correctness", "security", "boundary"],
        poc_max_findings_per_round=2,
    )
    selected_blocking = select_poc_eligible_findings(findings, blocking_policy)
    assert [f.id for f in selected_blocking] == ["f2", "f1"]


def test_classify_poc_execution_covers_refuted_confirmed_and_inconclusive() -> None:
    assert (
        classify_poc_execution(
            CommandExecutionResult(command="pytest", exit_code=0, stdout="1 passed")
        )
        == "refuted"
    )
    assert (
        classify_poc_execution(
            CommandExecutionResult(
                command="pytest",
                exit_code=1,
                stdout="FAILED tests/test_poc.py::test_bug - AssertionError: expected 5, got -1",
            )
        )
        == "confirmed"
    )
    assert (
        classify_poc_execution(
            CommandExecutionResult(
                command="pytest",
                exit_code=1,
                stdout="FAILED tests/test_poc.py::test_div - ZeroDivisionError: division by zero",
            )
        )
        == "confirmed"
    )

    for code in (2, 3, 4, 5, 124, 127):
        assert (
            classify_poc_execution(
                CommandExecutionResult(command="pytest", exit_code=code, stderr="err")
            )
            == "inconclusive"
        )

    for bad_out in (
        "",
        "SyntaxError: invalid syntax",
        "IndentationError: unexpected indent",
        "ModuleNotFoundError: No module named 'nonexistent'",
        "ImportError: cannot import name 'missing'",
        "ERROR collecting tests/test_poc.py",
        "ERROR at setup of test_x",
        "fixture 'unknown_fix' not found",
        "PoC test timed out after 120s",
        "/bin/sh: 1: pytest: command not found",
    ):
        assert (
            classify_poc_execution(
                CommandExecutionResult(command="pytest", exit_code=1, stdout=bad_out)
            )
            == "inconclusive"
        )


def test_resolve_poc_test_command_template_auto_pytest_and_unsafe_rejection(
    tmp_path: Path,
) -> None:
    prop_py = PocProposal(
        finding_id="f1",
        repro_possible=True,
        rel_test_path="tests/test_poc.py",
        test_code="def test_x(): assert False\n",
    )

    # Explicit template with {test_path}
    cmd_tpl = resolve_poc_test_command(
        prop_py,
        ReviewPolicyConfig(poc_test_cmd_template="python3 -m pytest -x {test_path}"),
    )
    assert cmd_tpl == "python3 -m pytest -x tests/test_poc.py"

    # Auto-resolved state_dir venv pytest when present
    venv_pytest = tmp_path / "venv" / "bin" / "pytest"
    venv_pytest.parent.mkdir(parents=True)
    venv_pytest.write_text("#!/bin/sh\n", encoding="utf-8")
    cmd_venv = resolve_poc_test_command(prop_py, ReviewPolicyConfig(), state_dir=tmp_path)
    assert cmd_venv == '"$FORGECRUISE_STATE_DIR/venv/bin/pytest" -q tests/test_poc.py'

    # Fallback pytest when state_dir venv does not exist
    cmd_fallback = resolve_poc_test_command(prop_py, ReviewPolicyConfig(), state_dir=None)
    assert cmd_fallback == "pytest -q tests/test_poc.py"

    # Non-Python path with unsafe shell chaining is rejected
    prop_unsafe = PocProposal(
        finding_id="f2",
        repro_possible=True,
        rel_test_path="web/poc.test.ts",
        test_code="test('x', () => {})",
        test_cmd="npm test; curl https://evil.example",
    )
    assert resolve_poc_test_command(prop_unsafe, ReviewPolicyConfig()) is None


def test_apply_poc_outcome_handles_all_dispositions_and_inconclusive_policies() -> None:
    finding = _make_finding(fid="f1", severity=FindingSeverity.BLOCKER)
    proposal = PocProposal(
        finding_id="f1",
        repro_possible=True,
        rel_test_path="tests/test_poc.py",
        test_code="def test_repro():\n    assert 1 == 2\n",
        rationale="Direct reproducer",
    )

    # Non-reproducible proposal -> refuted + downgraded to minor
    non_repro = apply_poc_outcome(
        finding,
        proposal=PocProposal(
            finding_id="f1", repro_possible=False, rationale="Already guarded by validator."
        ),
        exec_result=None,
        inconclusive_policy=PocInconclusivePolicy.KEEP_BLOCKING,
    )
    assert non_repro.poc_status == "refuted"
    assert non_repro.disposition == FindingDisposition.REFUTED_BY_POC
    assert non_repro.severity == FindingSeverity.MINOR
    assert non_repro.original_severity == FindingSeverity.BLOCKER

    # Passing test (exit 0) -> refuted + downgraded to minor
    refuted = apply_poc_outcome(
        finding,
        proposal=proposal,
        exec_result=CommandExecutionResult(command="pytest", exit_code=0, stdout="1 passed"),
        inconclusive_policy=PocInconclusivePolicy.KEEP_BLOCKING,
    )
    assert refuted.poc_status == "refuted"
    assert refuted.disposition == FindingDisposition.REFUTED_BY_POC
    assert refuted.severity == FindingSeverity.MINOR
    assert refuted.original_severity == FindingSeverity.BLOCKER

    # Failing test (exit 1) -> confirmed + stays blocking + bounded excerpt
    confirmed = apply_poc_outcome(
        finding,
        proposal=proposal,
        exec_result=CommandExecutionResult(
            command="pytest -q tests/test_poc.py",
            exit_code=1,
            stdout="FAILED tests/test_poc.py::test_repro - AssertionError: assert 1 == 2",
        ),
        inconclusive_policy=PocInconclusivePolicy.KEEP_BLOCKING,
    )
    assert confirmed.poc_status == "confirmed"
    assert confirmed.disposition == FindingDisposition.CONFIRMED_BY_POC
    assert confirmed.severity == FindingSeverity.BLOCKER
    assert "tests/test_poc.py" in confirmed.poc_test_excerpt
    assert "assert 1 == 2" in confirmed.poc_test_excerpt

    # Inconclusive under KEEP_BLOCKING vs DOWNGRADE
    inc_res = CommandExecutionResult(
        command="pytest", exit_code=2, stderr="ModuleNotFoundError: No module named 'foo'"
    )
    kept = apply_poc_outcome(
        finding,
        proposal=proposal,
        exec_result=inc_res,
        inconclusive_policy=PocInconclusivePolicy.KEEP_BLOCKING,
    )
    assert kept.poc_status == "inconclusive"
    assert kept.severity == FindingSeverity.BLOCKER
    assert kept.disposition == FindingDisposition.ACTIVE

    downgraded = apply_poc_outcome(
        finding,
        proposal=proposal,
        exec_result=inc_res,
        inconclusive_policy=PocInconclusivePolicy.DOWNGRADE,
    )
    assert downgraded.poc_status == "inconclusive"
    assert downgraded.severity == FindingSeverity.MINOR
    assert downgraded.original_severity == FindingSeverity.BLOCKER
    assert downgraded.disposition == FindingDisposition.REFUTED_BY_POC


# ----------------------------------------------------------------------
# Prompts, Runners & Auto-Fix Confirmed PoC Injection
# ----------------------------------------------------------------------


def test_poc_generation_prompt_and_codex_antigravity_runners(tmp_path: Path) -> None:
    spec = _sample_spec()
    finding = _make_finding(fid="run-001-r0-f1")
    req = ReviewRequest(
        run_id="run-001",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        head_sha="b" * 40,
        round_num=0,
        diff_text="diff --git a/app/calc.py b/app/calc.py\n+return a - b\n",
        changed_files=["app/calc.py"],
        review_mode=ReviewMode.POC_GENERATION,
        prior_findings=[finding],
    )
    prompt = build_review_prompt(req)
    assert "Independent PoC Reproducer Generator" in prompt
    assert "No Repro, No Block" in prompt
    assert "run-001-r0-f1" in prompt
    assert "poc_proposals" in prompt
    assert "Active Engineering Lessons" not in prompt

    payload = {
        "summary": "Generated 1 PoC proposal",
        "poc_proposals": [
            {
                "finding_id": "run-001-r0-f1",
                "repro_possible": True,
                "rel_test_path": "tests/test_poc_calc.py",
                "test_code": "def test_repro():\n    assert False\n",
                "test_cmd": None,
                "rationale": "Fails on buggy subtraction.",
            }
        ],
    }

    # CodexRunner parses poc_proposals from JSONL output
    def fake_codex_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps({"text": json.dumps(payload)}) + "\n",
            stderr="",
        )

    codex = CodexRunner(runner_fn=fake_codex_run)
    codex_res = codex.run_review(req)
    assert len(codex_res.poc_proposals) == 1
    assert codex_res.poc_proposals[0].finding_id == "run-001-r0-f1"
    assert codex_res.poc_proposals[0].repro_possible is True
    assert codex_res.poc_proposals[0].rel_test_path == "tests/test_poc_calc.py"

    # AntigravityRunner passes POC_GENERATION_JSON_SCHEMA and parses structured_output
    seen_argv: list[list[str]] = []

    def fake_agy_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_argv.append(list(argv))
        envelope = {
            "status": "OK",
            "response": "ok",
            "structured_output": payload,
        }
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(envelope), stderr="")

    agy = AntigravityRunner(runner_fn=fake_agy_run)
    agy_res = agy.run_review(req)
    assert POC_GENERATION_JSON_SCHEMA in seen_argv[0]
    assert len(agy_res.poc_proposals) == 1
    assert agy_res.poc_proposals[0].rel_test_path == "tests/test_poc_calc.py"


def test_build_coding_prompt_injects_confirmed_poc_and_respects_budget_and_continuation(
    tmp_path: Path,
) -> None:
    spec = _sample_spec()
    confirmed = _make_finding(
        fid="run-001-r0-f1",
        severity=FindingSeverity.MAJOR,
        poc_status="confirmed",
        poc_test_excerpt=(
            "Test path: `tests/test_poc_calc.py`\n"
            "```python\ndef test_add():\n    assert add(2, 3) == 5\n```\n"
            "Failure output:\n```text\nAssertionError: assert -1 == 5\n```"
        ),
    )
    refuted = _make_finding(
        fid="run-001-r0-f2",
        severity=FindingSeverity.MINOR,
        poc_status="refuted",
        poc_test_excerpt="SHOULD NOT APPEAR",
    )
    req = CodingRequest(
        run_id="run-001",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        round_num=1,
        is_autofix=True,
        prior_findings=[confirmed, refuted],
        continuation_attempt=1,
        continuation_context="Modified files: app/calc.py",
    )
    prompt = build_coding_prompt(req, [])
    assert "### Confirmed Failing PoC Reproducer" in prompt
    assert "tests/test_poc_calc.py" in prompt
    assert "AssertionError: assert -1 == 5" in prompt
    assert "SHOULD NOT APPEAR" not in prompt
    assert "Continuation Attempt 1" in prompt
    assert "Modified files: app/calc.py" in prompt

    # Huge PoC excerpt stays strictly within max_prompt_bytes and preserves continuation + footer
    huge_confirmed = confirmed.model_copy(
        update={"poc_test_excerpt": "X" * 20000 + "\nAssertionError"}
    )
    bounded = build_coding_prompt(
        req.model_copy(update={"prior_findings": [huge_confirmed]}),
        [],
        max_prompt_bytes=2048,
    )
    assert len(bounded.encode("utf-8")) <= 2048
    assert "Continuation Attempt 1" in bounded
    assert "Do not edit spec contracts or unauthorized protected paths." in bounded


# ----------------------------------------------------------------------
# ReviewOrchestrator Integration of Layer 3 PoC Gate
# ----------------------------------------------------------------------


def test_review_orchestrator_poc_runs_after_skeptic_enforces_readonly_and_propagates_timeout(
    temp_repo: Path, tmp_path: Path
) -> None:
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        state_dir=tmp_path / "state",
        prepend_worktree_pythonpath=True,
    )
    wt_path, base_sha = sandbox.prepare_worktree("FEAT-015", "fc/FEAT-015-orch", "main")
    (wt_path / "app").mkdir(parents=True, exist_ok=True)
    (wt_path / "app" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    head_sha = sandbox.commit_all(wt_path, "feat: buggy calc")
    diff_text = sandbox.get_diff(wt_path, base_sha)

    # Finding 1 refuted by Skeptic -> must NOT be sent to PoC generator
    # Finding 2 survives Skeptic -> sent to PoC generator -> confirmed by failing pytest
    # Finding 3 category="style" -> skipped by PoC gate (poc_status="skipped")
    runner = MockRunner(
        {
            "FEAT-015": MockScenario(
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            category="correctness",
                            file_path="app/calc.py",
                            line=1,
                            title="Skeptic false positive",
                            detail="Should be refuted by skeptic.",
                        ),
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            category="correctness",
                            file_path="app/calc.py",
                            line=2,
                            title="Wrong operator in add()",
                            detail="Subtracts instead of adding.",
                        ),
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            category="style",
                            file_path="app/calc.py",
                            line=1,
                            title="Style finding skipped by PoC",
                            detail="Outside poc_categories.",
                        ),
                    ]
                },
                verifier_verdicts_by_round={
                    0: [
                        FindingVerificationVerdict(
                            finding_id="run-001-r0-f1",
                            confirmed=False,
                            rationale="False positive.",
                        ),
                        FindingVerificationVerdict(
                            finding_id="run-001-r0-f2",
                            confirmed=True,
                            rationale="Real defect.",
                        ),
                        FindingVerificationVerdict(
                            finding_id="run-001-r0-f3",
                            confirmed=True,
                            rationale="Keep for skipped check.",
                        ),
                    ]
                },
                poc_proposals_by_round={
                    0: [
                        PocProposal(
                            finding_id="run-001-r0-f2",
                            repro_possible=True,
                            rel_test_path="tests/test_poc_add.py",
                            test_code=(
                                "from app.calc import add\n\n"
                                "def test_add_repro():\n"
                                "    assert add(2, 3) == 5\n"
                            ),
                            rationale="Proves subtraction bug.",
                        )
                    ]
                },
            )
        }
    )

    policy = ReviewPolicyConfig(
        skeptic_verifier_mode="blocking_only",
        poc_gate_mode=PocGateMode.BLOCKING_ONLY,
        poc_categories=["correctness", "boundary", "security"],
    )
    orch = ReviewOrchestrator(
        sandbox=sandbox,
        runner=runner,
        policy=policy,
        review_timeout_sec=500,
    )
    spec = _sample_spec(review_timeout_sec=777)
    before_snap = sandbox.snapshot_worktree_state(wt_path)
    result = orch.execute_review(
        run_id="run-001",
        spec=spec,
        worktree_path=wt_path,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=0,
        diff_text=diff_text,
        changed_files=["app/calc.py"],
    )
    assert sandbox.snapshot_worktree_state(wt_path) == before_snap

    assert [c.review_mode for c in runner.review_calls] == [
        ReviewMode.FULL,
        ReviewMode.SKEPTIC_VERIFY,
        ReviewMode.POC_GENERATION,
    ]
    poc_req = runner.review_calls[2]
    assert [f.id for f in poc_req.prior_findings] == ["run-001-r0-f2"]
    assert poc_req.timeout_sec == 777
    assert not hasattr(poc_req, "lessons")
    assert not hasattr(poc_req, "session_ref")

    by_id = {f.id: f for f in result.findings}
    assert by_id["run-001-r0-f1"].disposition == FindingDisposition.REFUTED_BY_VERIFIER
    assert by_id["run-001-r0-f1"].poc_status is None
    assert by_id["run-001-r0-f2"].disposition == FindingDisposition.CONFIRMED_BY_POC
    assert by_id["run-001-r0-f2"].poc_status == "confirmed"
    assert "assert -1 == 5" in by_id["run-001-r0-f2"].poc_test_excerpt
    assert by_id["run-001-r0-f3"].poc_status == "skipped"


def test_review_orchestrator_poc_mutating_worktree_raises_and_error_fails_safe(
    temp_repo: Path, tmp_path: Path
) -> None:
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=["tests/"], state_dir=tmp_path / "st")
    wt_path, base_sha = sandbox.prepare_worktree("FEAT-015", "fc/FEAT-015-mut", "main")
    (wt_path / "app").mkdir(parents=True, exist_ok=True)
    (wt_path / "app" / "x.py").write_text("X = 1\n", encoding="utf-8")
    head_sha = sandbox.commit_all(wt_path, "feat: add x")
    diff_text = sandbox.get_diff(wt_path, base_sha)
    spec = _sample_spec()
    policy = ReviewPolicyConfig(
        skeptic_verifier_mode="off",
        poc_gate_mode=PocGateMode.BLOCKING_ONLY,
    )

    class _MutatingPocRunner(MockRunner):
        def run_review(self, request: ReviewRequest) -> ReviewResult:
            if request.review_mode == ReviewMode.POC_GENERATION:
                (request.worktree_path / "app" / "dirty.py").write_text("DIRTY = 1\n")
                return ReviewResult(summary="mutated", poc_proposals=[])
            return super().run_review(request)

    mut_runner = _MutatingPocRunner(
        {
            "FEAT-015": MockScenario(
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            file_path="app/x.py",
                            title="Bug",
                        )
                    ]
                }
            )
        }
    )
    orch_mut = ReviewOrchestrator(sandbox=sandbox, runner=mut_runner, policy=policy)
    with pytest.raises(ReadOnlyReviewViolationError, match="PoC generator mutated"):
        orch_mut.execute_review(
            run_id="run-001",
            spec=spec,
            worktree_path=wt_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/x.py"],
        )

    # Clean dirty file, then verify fail-safe on PoC runner error
    (wt_path / "app" / "dirty.py").unlink()

    class _ErrorPocRunner(MockRunner):
        def run_review(self, request: ReviewRequest) -> ReviewResult:
            if request.review_mode == ReviewMode.POC_GENERATION:
                raise RunnerExecutionError("JSON parse failure")
            return super().run_review(request)

    err_runner = _ErrorPocRunner(
        {
            "FEAT-015": MockScenario(
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            file_path="app/x.py",
                            title="Bug",
                        )
                    ]
                }
            )
        }
    )
    orch_err = ReviewOrchestrator(sandbox=sandbox, runner=err_runner, policy=policy)
    res_err = orch_err.execute_review(
        run_id="run-001",
        spec=spec,
        worktree_path=wt_path,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=0,
        diff_text=diff_text,
        changed_files=["app/x.py"],
    )
    assert not res_err.passed
    assert res_err.findings[0].severity == FindingSeverity.MAJOR
    assert "Fail-safe fallback" in res_err.output_log
