"""Offline subprocess fixture tests for `AntigravityRunner` and Reviewer isolation."""

from __future__ import annotations

import inspect
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from forgecruise.models import (
    CodingRequest,
    FindingSeverity,
    Lesson,
    LessonStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.runners.antigravity import (
    REVIEW_JSON_SCHEMA,
    SKEPTIC_VERIFY_JSON_SCHEMA,
    AntigravityRunner,
)
from forgecruise.runners.codex import (
    MAX_CLI_PROMPT_BYTES,
    RunnerExecutionError,
    RunnerTimeoutError,
)


def _sample_spec() -> SpecContract:
    return SpecContract(
        id="FIX-010",
        slug="retry-backoff",
        title="Add jittered backoff on transient API errors",
        kind=SpecKind.FIX,
        status=SpecStatus.ACTIVE,
        target_branch="master",
        allowed_paths=["forgecruise/hosts/github.py"],
        body_markdown="## Goal\nRetry transient 5xx responses safely.\n",
    )


def _sample_lesson() -> Lesson:
    return Lesson(
        id="LES-009",
        title="Never inject Bot GH_TOKEN into human PR approval calls",
        status=LessonStatus.ACTIVE,
        applies_to_kinds=[SpecKind.FIX],
        path_globs=["forgecruise/hosts/**"],
        cue="Editing GitHubCLIAdapter methods",
        guidance="Keep approve_pull_request using human gh credentials.",
        counterexample="Passing Bot token to gh pr review --approve fails self-approval.",
    )


def test_antigravity_runner_coding_and_epistemically_isolated_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ghs_secret_should_be_stripped")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")

    captured: list[tuple[list[str], dict[str, str]]] = []
    spec = _sample_spec()
    lesson = _sample_lesson()

    def fake_runner(
        argv: list[str],
        *,
        env: dict[str, str],
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        captured.append((list(argv), dict(env)))
        if "--sandbox" in argv:
            envelope = {
                "conversation_id": "conv-rev-1",
                "status": "SUCCESS",
                "response": '{"summary":"Found one major issue.","findings":[]}',
                "structured_output": {
                    "summary": "Found one major issue.",
                    "findings": [
                        {
                            "severity": "major",
                            "category": "correctness",
                            "file_path": "forgecruise/hosts/github.py",
                            "line": 88,
                            "title": "Missing timeout bound",
                            "detail": "Ensure urllib timeout is always positive.",
                        }
                    ],
                },
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(envelope), stderr="")

        envelope = {
            "conversation_id": "conv-code-1",
            "status": "SUCCESS",
            "response": "Updated forgecruise/hosts/github.py with retry logic.\nAll tests pass.",
        }
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(envelope), stderr="")

    runner = AntigravityRunner(agy_bin="agy", model="Gemini Neon (High)", runner_fn=fake_runner)

    coding_req = CodingRequest(
        run_id="run-010",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
        round_num=0,
    )
    coding_res = runner.run_coding(coding_req, [lesson])
    assert "Updated forgecruise/hosts/github.py" in coding_res.summary

    coding_argv, coding_env = captured[0]
    assert "--output-format" in coding_argv
    assert "--dangerously-skip-permissions" in coding_argv
    assert "--model" in coding_argv
    assert "Gemini Neon (High)" in coding_argv
    assert "LES-009" in coding_argv[-1]
    assert "GH_TOKEN" not in coding_env
    assert coding_env.get("HTTPS_PROXY") == "http://127.0.0.1:7890"

    # Epistemic Isolation: signature and review prompt carry ZERO lessons
    assert "lessons" not in inspect.signature(runner.run_review).parameters

    review_req = ReviewRequest(
        run_id="run-010",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
        head_sha="1" * 40,
        round_num=0,
        diff_text="+timeout=15\n",
        changed_files=["forgecruise/hosts/github.py"],
    )
    review_res = runner.run_review(review_req)
    assert review_res.passed is False
    assert len(review_res.findings) == 1
    assert review_res.findings[0].severity == FindingSeverity.MAJOR
    assert review_res.findings[0].line == 88

    review_argv, review_env = captured[1]
    assert "--sandbox" in review_argv
    assert "--json-schema" in review_argv
    assert REVIEW_JSON_SCHEMA in review_argv
    assert "--dangerously-skip-permissions" not in review_argv
    assert "LES-009" not in review_argv[-1]
    assert "Active Engineering Lessons" not in review_argv[-1]
    assert "GH_TOKEN" not in review_env


def test_antigravity_runner_handles_cli_and_envelope_errors(tmp_path: Path) -> None:
    spec = _sample_spec()
    req = CodingRequest(
        run_id="run-011",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
    )

    def error_status_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        payload = {"status": "ERROR", "error": "INVALID_ARGUMENT: schema mismatch"}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    runner_err = AntigravityRunner(agy_bin="agy", runner_fn=error_status_runner)
    with pytest.raises(RunnerExecutionError, match="schema mismatch"):
        runner_err.run_coding(req, [])

    def nonzero_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="agy crashed")

    runner_fail = AntigravityRunner(agy_bin="agy", runner_fn=nonzero_runner)
    with pytest.raises(RunnerExecutionError, match="agy crashed"):
        runner_fail.run_coding(req, [])


def test_antigravity_runner_bounds_oversized_review_diff_and_preserves_isolation(
    tmp_path: Path,
) -> None:
    captured_argvs: list[list[str]] = []
    spec = _sample_spec()
    base_sha = "1" * 40
    head_sha = "2" * 40
    huge_diff = ("+line_with_utf8_数据_" + ("z" * 100) + "\n") * 2000
    assert len(huge_diff.encode("utf-8")) > 200 * 1024

    def fake_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_argvs.append(list(argv))
        envelope = {
            "conversation_id": "conv-big-rev",
            "status": "SUCCESS",
            "response": '{"summary":"Clean review.","findings":[]}',
            "structured_output": {"summary": "Clean review.", "findings": []},
        }
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(envelope), stderr="")

    runner = AntigravityRunner(agy_bin="agy", runner_fn=fake_runner)
    assert "lessons" not in inspect.signature(runner.run_review).parameters

    result = runner.run_review(
        ReviewRequest(
            run_id="run-big-rev",
            spec=spec,
            worktree_path=tmp_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=huge_diff,
            changed_files=["forgecruise/hosts/github.py"],
        )
    )
    assert result.passed is True
    assert len(captured_argvs) == 1
    prompt_arg = captured_argvs[0][-1]
    assert len(prompt_arg.encode("utf-8")) <= MAX_CLI_PROMPT_BYTES
    assert f"- Base SHA: `{base_sha}`" in prompt_arg
    assert f"- Head SHA: `{head_sha}`" in prompt_arg
    assert f"git diff {base_sha} {head_sha} -- <file>" in prompt_arg
    assert "Active Engineering Lessons" not in prompt_arg
    assert "LES-009" not in prompt_arg


def test_antigravity_runner_delta_verify_schema_and_evidence_fields(tmp_path: Path) -> None:
    schema_obj = json.loads(REVIEW_JSON_SCHEMA)
    finding_props = schema_obj["properties"]["findings"]["items"]["properties"]
    assert "evidence_trace" in finding_props
    assert "spec_clause" in finding_props
    assert "origin_finding_id" in finding_props
    assert schema_obj["properties"]["findings"]["items"]["required"] == [
        "severity",
        "category",
        "title",
        "detail",
    ]

    spec = _sample_spec()
    prior_finding = ReviewFinding(
        id="run-010-r0-f1",
        run_id="run-010",
        round_num=0,
        severity=FindingSeverity.MAJOR,
        category="correctness",
        file_path="forgecruise/hosts/github.py",
        line=88,
        title="Missing timeout bound",
        detail="Timeout must be positive.",
    )
    captured_prompts: list[str] = []

    def fake_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_prompts.append(argv[-1])
        envelope = {
            "conversation_id": "conv-delta-1",
            "status": "SUCCESS",
            "response": "{}",
            "structured_output": {
                "summary": "Unresolved timeout bound.",
                "findings": [
                    {
                        "severity": "major",
                        "category": "correctness",
                        "file_path": "forgecruise/hosts/github.py",
                        "line": 88,
                        "title": "Missing timeout bound",
                        "detail": "Still accepts timeout=0.",
                        "evidence_trace": "github.py:88 -> timeout=0 -> hangs forever",
                        "spec_clause": "Retry transient 5xx responses safely",
                        "origin_finding_id": "run-010-r0-f1",
                    }
                ],
            },
        }
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(envelope), stderr="")

    runner = AntigravityRunner(agy_bin="agy", runner_fn=fake_runner)
    res = runner.run_review(
        ReviewRequest(
            run_id="run-010",
            spec=spec,
            worktree_path=tmp_path,
            base_sha="1" * 40,
            prev_head_sha="2" * 40,
            head_sha="3" * 40,
            round_num=1,
            diff_text="full diff",
            changed_files=["forgecruise/hosts/github.py"],
            review_mode=ReviewMode.DELTA_VERIFY,
            delta_diff_text="+timeout = 0\n",
            delta_changed_files=["forgecruise/hosts/github.py"],
            prior_findings=[prior_finding],
        )
    )
    assert res.passed is False
    assert len(res.findings) == 1
    finding = res.findings[0]
    assert finding.evidence_trace == "github.py:88 -> timeout=0 -> hangs forever"
    assert finding.spec_clause == "Retry transient 5xx responses safely"
    assert finding.origin_finding_id == "run-010-r0-f1"

    prompt = captured_prompts[0]
    assert "findings: []" in prompt
    assert "Frozen Issue Ledger" in prompt
    assert "run-010-r0-f1" in prompt
    assert "+timeout = 0" in prompt
    assert "Active Engineering Lessons" not in prompt
    assert "LES-009" not in prompt


def test_antigravity_runner_skeptic_verify_schema_and_verdict_parsing(tmp_path: Path) -> None:
    schema_obj = json.loads(SKEPTIC_VERIFY_JSON_SCHEMA)
    verdict_props = schema_obj["properties"]["verdicts"]["items"]["properties"]
    assert {"finding_id", "confirmed", "adjusted_severity", "rationale"} <= set(verdict_props)
    assert schema_obj["required"] == ["summary", "verdicts"]

    spec = _sample_spec()
    candidate = ReviewFinding(
        id="run-010-r0-f1",
        run_id="run-010",
        round_num=0,
        severity=FindingSeverity.MAJOR,
        category="correctness",
        file_path="forgecruise/hosts/github.py",
        line=88,
        title="Speculative timeout claim",
        detail="Claimed timeout can be negative.",
    )
    captured_argvs: list[list[str]] = []

    def fake_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_argvs.append(list(argv))
        envelope = {
            "conversation_id": "conv-skeptic-1",
            "status": "SUCCESS",
            "response": "{}",
            "structured_output": {
                "summary": "Refuted 1 false positive.",
                "verdicts": [
                    {
                        "finding_id": "run-010-r0-f1",
                        "confirmed": False,
                        "rationale": "Pydantic Field(ge=1) already prevents non-positive timeout.",
                    }
                ],
            },
        }
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(envelope), stderr="")

    runner = AntigravityRunner(agy_bin="agy", model="Gemini Neon (Medium)", runner_fn=fake_runner)
    res = runner.run_review(
        ReviewRequest(
            run_id="run-010",
            spec=spec,
            worktree_path=tmp_path,
            base_sha="1" * 40,
            head_sha="2" * 40,
            round_num=0,
            diff_text="+timeout = 15\n",
            changed_files=["forgecruise/hosts/github.py"],
            review_mode=ReviewMode.SKEPTIC_VERIFY,
            prior_findings=[candidate],
        )
    )
    assert res.findings == []
    assert len(res.verdicts) == 1
    assert res.verdicts[0].finding_id == "run-010-r0-f1"
    assert res.verdicts[0].confirmed is False
    assert "Pydantic Field(ge=1)" in res.verdicts[0].rationale

    argv = captured_argvs[0]
    assert "--sandbox" in argv
    assert SKEPTIC_VERIFY_JSON_SCHEMA in argv
    assert REVIEW_JSON_SCHEMA not in argv
    assert "Active Engineering Lessons" not in argv[-1]
    assert "LES-009" not in argv[-1]


def test_antigravity_runner_decoupled_timeouts_and_typed_timeout_classification(
    tmp_path: Path,
) -> None:
    spec = _sample_spec()
    captured: list[tuple[list[str], int]] = []

    def ok_runner(
        argv: list[str],
        *,
        timeout: int,
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        captured.append((list(argv), timeout))
        if "--sandbox" in argv:
            envelope = {
                "status": "SUCCESS",
                "response": "{}",
                "structured_output": {"summary": "Clean", "findings": []},
            }
        else:
            envelope = {"status": "SUCCESS", "response": "Done"}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(envelope), stderr="")

    # Defaults: coding=1800s, review=900s, subprocess timeout = effective + 30
    runner = AntigravityRunner(agy_bin="agy", runner_fn=ok_runner)
    assert runner.coding_timeout_sec == 1800
    assert runner.review_timeout_sec == 900

    coding_req = CodingRequest(
        run_id="run-agy-t",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
    )
    review_req = ReviewRequest(
        run_id="run-agy-t",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
        head_sha="1" * 40,
        diff_text="+x = 1\n",
    )
    runner.run_coding(coding_req, [])
    runner.run_review(review_req)
    runner.run_coding(coding_req.model_copy(update={"timeout_sec": 2400}), [])
    runner.run_review(review_req.model_copy(update={"timeout_sec": 420}))

    def _print_timeout_flag(argv: list[str]) -> str:
        idx = argv.index("--print-timeout")
        return argv[idx + 1]

    assert [_print_timeout_flag(argv) for argv, _ in captured] == [
        "1800s",
        "900s",
        "2400s",
        "420s",
    ]
    assert [sub_timeout for _, sub_timeout in captured] == [1830, 930, 2430, 450]

    # Legacy timeout_sec acts as fallback when stage timeouts are omitted
    legacy = AntigravityRunner(agy_bin="agy", timeout_sec=600, runner_fn=ok_runner)
    assert legacy.coding_timeout_sec == 600
    assert legacy.review_timeout_sec == 600
    assert legacy.timeout_sec == 600

    # 1. agy non-zero exit with "print timeout after ..." -> RunnerTimeoutError
    def agy_print_timeout_nonzero(
        argv: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "error": "print timeout after 900s",
                    "response": "Edited 2 files before hitting print timeout",
                }
            ),
            stderr="",
        )

    runner_print_to = AntigravityRunner(
        agy_bin="agy",
        coding_timeout_sec=900,
        runner_fn=agy_print_timeout_nonzero,
    )
    with pytest.raises(RunnerTimeoutError) as exc_nonzero:
        runner_print_to.run_coding(coding_req, [])
    assert exc_nonzero.value.timeout_sec == 900
    assert "Edited 2 files" in exc_nonzero.value.partial_output

    # 2. agy exit 0 with status == "ERROR" and timeout diagnostic -> RunnerTimeoutError
    def agy_envelope_timeout(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps(
                {
                    "status": "ERROR",
                    "error": "DEADLINE_EXCEEDED: agent turn timed out",
                    "response": "Partial worktree edits complete",
                }
            ),
            stderr="",
        )

    runner_env_to = AntigravityRunner(
        agy_bin="agy",
        coding_timeout_sec=600,
        runner_fn=agy_envelope_timeout,
    )
    with pytest.raises(RunnerTimeoutError) as exc_env:
        runner_env_to.run_coding(coding_req, [])
    assert exc_env.value.timeout_sec == 600
    assert "Partial worktree edits" in exc_env.value.partial_output

    # 3. subprocess.TimeoutExpired -> RunnerTimeoutError
    def subprocess_timeout(argv: list[str], *, timeout: int, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(
            cmd=argv,
            timeout=timeout,
            output="stdout partial line",
            stderr="",
        )

    runner_sub_to = AntigravityRunner(
        agy_bin="agy",
        coding_timeout_sec=300,
        runner_fn=subprocess_timeout,
    )
    with pytest.raises(RunnerTimeoutError) as exc_sub:
        runner_sub_to.run_coding(coding_req, [])
    assert exc_sub.value.timeout_sec == 300
    assert "stdout partial line" in exc_sub.value.partial_output

    # 4. Non-timeout CLI failure remains plain RunnerExecutionError (NOT RunnerTimeoutError)
    def non_timeout_err(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="authentication failed")

    runner_auth = AntigravityRunner(agy_bin="agy", runner_fn=non_timeout_err)
    with pytest.raises(RunnerExecutionError) as exc_auth:
        runner_auth.run_coding(coding_req, [])
    assert not isinstance(exc_auth.value, RunnerTimeoutError)
