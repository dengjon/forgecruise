"""Offline subprocess fixture tests for stdin-first `AntigravityRunner` and Reviewer isolation."""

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
    ReasoningEffort,
    ReviewRequest,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.runners._protocol import (
    MAX_REVIEW_DIFF_BYTES,
    RunnerExecutionError,
    RunnerTimeoutError,
)
from forgecruise.runners.antigravity import (
    REVIEW_JSON_SCHEMA,
    SKEPTIC_VERIFY_JSON_SCHEMA,
    AntigravityRunner,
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


def test_antigravity_runner_stdin_protocol_model_effort_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ghs_secret_should_be_stripped")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")

    captured: list[tuple[list[str], dict[str, str], str]] = []
    spec = _sample_spec()
    lesson = _sample_lesson()

    def fake_runner(
        argv: list[str],
        *,
        env: dict[str, str],
        input: str = "",
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        captured.append((list(argv), dict(env), input))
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

    runner = AntigravityRunner(
        agy_bin="agy",
        model="Gemini Neon (High)",
        effort=ReasoningEffort.HIGH,
        runner_fn=fake_runner,
    )

    coding_req = CodingRequest(
        run_id="run-010",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
        round_num=0,
    )
    coding_res = runner.run_coding(coding_req, [lesson])
    assert "Updated forgecruise/hosts/github.py" in coding_res.summary

    coding_argv, coding_env, coding_stdin = captured[0]
    assert "--output-format" in coding_argv
    assert "--dangerously-skip-permissions" in coding_argv
    assert "--model" in coding_argv
    assert "Gemini Neon (High)" in coding_argv
    assert "--effort" in coding_argv
    assert "high" in coding_argv
    assert coding_argv[-2:] == ["-p", "--"]
    assert "LES-009" not in " ".join(coding_argv)
    assert "LES-009" in coding_stdin
    assert "GH_TOKEN" not in coding_env
    assert coding_env.get("HTTPS_PROXY") == "http://127.0.0.1:7890"

    # Epistemic Isolation: signature and review prompt carry ZERO lessons
    assert "lessons" not in inspect.signature(runner.run_review).parameters

    # Per-request model/effort override wins over constructor defaults
    review_req = ReviewRequest(
        run_id="run-010",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
        head_sha="1" * 40,
        round_num=0,
        diff_text="+timeout=15\n",
        changed_files=["forgecruise/hosts/github.py"],
        model="Gemini Carbon (Medium)",
        effort=ReasoningEffort.MEDIUM,
    )
    review_res = runner.run_review(review_req)
    assert review_res.passed is False
    assert len(review_res.findings) == 1
    assert review_res.findings[0].severity == FindingSeverity.MAJOR
    assert review_res.findings[0].line == 88

    review_argv, review_env, review_stdin = captured[1]
    assert "--sandbox" in review_argv
    assert "--json-schema" in review_argv
    assert REVIEW_JSON_SCHEMA in review_argv
    assert "--dangerously-skip-permissions" not in review_argv
    assert review_argv[review_argv.index("--model") + 1] == "Gemini Carbon (Medium)"
    assert review_argv[review_argv.index("--effort") + 1] == "medium"
    assert review_argv[-2:] == ["-p", "--"]
    assert "LES-009" not in review_stdin
    assert "Active Engineering Lessons" not in review_stdin
    assert "GH_TOKEN" not in review_env


def test_antigravity_runner_json_schemas_allow_null_on_nullable_fields() -> None:
    review_schema = json.loads(REVIEW_JSON_SCHEMA)
    finding_props = review_schema["properties"]["findings"]["items"]["properties"]
    assert finding_props["file_path"]["type"] == ["string", "null"]
    assert finding_props["line"]["type"] == ["integer", "null"]
    assert finding_props["spec_clause"]["type"] == ["string", "null"]
    assert finding_props["origin_finding_id"]["type"] == ["string", "null"]
    assert review_schema["properties"]["findings"]["items"]["required"] == [
        "severity",
        "category",
        "title",
        "detail",
    ]

    skeptic_schema = json.loads(SKEPTIC_VERIFY_JSON_SCHEMA)
    verdict_props = skeptic_schema["properties"]["verdicts"]["items"]["properties"]
    assert verdict_props["adjusted_severity"]["type"] == ["string", "null"]
    assert None in verdict_props["adjusted_severity"]["enum"]
    assert skeptic_schema["required"] == ["summary", "verdicts"]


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


def test_antigravity_runner_bounds_oversized_review_diff_over_stdin(tmp_path: Path) -> None:
    captured_stdins: list[str] = []
    spec = _sample_spec()
    base_sha = "1" * 40
    head_sha = "2" * 40
    huge_diff = ("+line_with_utf8_数据_" + ("z" * 100) + "\n") * 2000
    assert len(huge_diff.encode("utf-8")) > 200 * 1024

    def fake_runner(
        argv: list[str], *, input: str = "", **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        captured_stdins.append(input)
        envelope = {
            "conversation_id": "conv-big-rev",
            "status": "SUCCESS",
            "response": '{"summary":"Clean review.","findings":[]}',
            "structured_output": {"summary": "Clean review.", "findings": []},
        }
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(envelope), stderr="")

    runner = AntigravityRunner(agy_bin="agy", runner_fn=fake_runner)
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
    assert len(captured_stdins) == 1
    prompt_in = captured_stdins[0]
    assert len(prompt_in.encode("utf-8")) < MAX_REVIEW_DIFF_BYTES + 8192
    assert f"git diff {base_sha} {head_sha} -- <file>" in prompt_in
    assert "Active Engineering Lessons" not in prompt_in


def test_antigravity_runner_timeout_classification_avoids_fast_fail_misattribution(
    tmp_path: Path,
) -> None:
    spec = _sample_spec()
    coding_req = CodingRequest(
        run_id="run-agy-t",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
    )

    # 1. Explicit `print timeout` diagnostic -> RunnerTimeoutError
    def agy_print_timeout(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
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
        runner_fn=agy_print_timeout,
    )
    with pytest.raises(RunnerTimeoutError) as exc_to:
        runner_print_to.run_coding(coding_req, [])
    assert exc_to.value.timeout_sec == 900
    assert "Edited 2 files" in exc_to.value.partial_output

    # 2. Fast-fail upstream/network errors containing "timed out" / "DEADLINE_EXCEEDED"
    # must remain plain RunnerExecutionError (NOT RunnerTimeoutError)!
    for fast_fail_msg in (
        "DEADLINE_EXCEEDED: upstream RPC timed out after 5s",
        "TLS handshake timeout while connecting to API",
    ):

        def fast_fail_runner(
            argv: list[str], msg: str = fast_fail_msg, **_kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"status": "ERROR", "error": msg}),
                stderr="",
            )

        runner_ff = AntigravityRunner(agy_bin="agy", runner_fn=fast_fail_runner)
        with pytest.raises(RunnerExecutionError) as exc_ff:
            runner_ff.run_coding(coding_req, [])
        assert not isinstance(exc_ff.value, RunnerTimeoutError)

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
