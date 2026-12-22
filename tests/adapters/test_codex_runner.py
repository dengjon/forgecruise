"""Offline subprocess fixture tests for `CodexRunner` and Reviewer lesson-exclusion invariant."""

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
from forgecruise.runners.codex import (
    MAX_CLI_PROMPT_BYTES,
    MAX_REVIEW_DIFF_BYTES,
    CodexRunner,
    RunnerExecutionError,
    RunnerTimeoutError,
    _parse_skeptic_verdicts_json,
    _truncate_utf8_bytes,
    build_coding_prompt,
    build_review_prompt,
)


def _sample_spec() -> SpecContract:
    return SpecContract(
        id="FIX-001",
        slug="null-guard",
        title="Guard null payload in parser",
        kind=SpecKind.FIX,
        status=SpecStatus.ACTIVE,
        target_branch="main",
        allowed_paths=["forgecruise/specs.py"],
        body_markdown="## Goal\nHandle empty YAML safely.\n",
    )


def _sample_lesson() -> Lesson:
    return Lesson(
        id="LES-001",
        title="Always preserve deterministic sort order in YAML output",
        status=LessonStatus.ACTIVE,
        applies_to_kinds=[SpecKind.FIX],
        path_globs=["forgecruise/**"],
        cue="Serializing YAML frontmatter",
        guidance="Pass sort_keys=False to yaml.safe_dump.",
        counterexample="Default alphabetical key sorting scrambles frontmatter readability.",
    )


def test_codex_runner_coding_injects_lessons_while_review_is_epistemically_isolated(
    tmp_path: Path,
) -> None:
    captured_calls: list[tuple[list[str], dict[str, str]]] = []
    spec = _sample_spec()
    lesson = _sample_lesson()

    def fake_runner(
        argv: list[str],
        *,
        env: dict[str, str],
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        captured_calls.append((list(argv), dict(env)))
        if "--sandbox" in argv and "read-only" in argv:
            verdict = {
                "summary": "Found one blocking edge case.",
                "findings": [
                    {
                        "severity": "blocker",
                        "category": "correctness",
                        "file_path": "forgecruise/specs.py",
                        "line": 42,
                        "title": "Missing empty string check",
                        "detail": "Empty input still raises KeyError.",
                    }
                ],
            }
            jsonl = json.dumps({"type": "message", "text": f"```json\n{json.dumps(verdict)}\n```"})
            return subprocess.CompletedProcess(argv, 0, stdout=f"{jsonl}\n", stderr="")

        jsonl = json.dumps({"type": "message", "text": "Updated forgecruise/specs.py cleanly."})
        return subprocess.CompletedProcess(argv, 0, stdout=f"{jsonl}\n", stderr="")

    runner = CodexRunner(codex_bin="codex", runner_fn=fake_runner)

    coding_req = CodingRequest(
        run_id="run-001",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
        round_num=0,
    )
    coding_res = runner.run_coding(coding_req, [lesson])
    assert "Updated forgecruise/specs.py" in coding_res.summary

    coding_argv, coding_env = captured_calls[0]
    assert coding_argv[1:4] == ["exec", "--json", "--full-auto"]
    assert "LES-001" in coding_argv[4]
    assert "Pass sort_keys=False" in coding_argv[4]
    assert "GH_TOKEN" not in coding_env

    # Verify Reviewer signature and prompt have ZERO access to lessons
    assert "lessons" not in inspect.signature(runner.run_review).parameters
    assert "lessons" not in inspect.signature(build_review_prompt).parameters

    review_req = ReviewRequest(
        run_id="run-001",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
        head_sha="1" * 40,
        round_num=0,
        diff_text="--- a/forgecruise/specs.py\n+++ b/forgecruise/specs.py\n@@ -1 +1 @@\n-x\n+y\n",
        changed_files=["forgecruise/specs.py"],
    )
    review_res = runner.run_review(review_req)
    assert review_res.passed is False
    assert len(review_res.findings) == 1
    assert review_res.findings[0].severity == FindingSeverity.BLOCKER

    review_argv, _ = captured_calls[1]
    assert review_argv[1:5] == ["exec", "--json", "--sandbox", "read-only"]
    assert "LES-001" not in review_argv[5]
    assert "Active Engineering Lessons" not in review_argv[5]

    # Also verify build_coding_prompt formats autofix findings cleanly
    autofix_prompt = build_coding_prompt(
        coding_req.model_copy(
            update={
                "round_num": 1,
                "is_autofix": True,
                "prior_findings": review_res.findings,
                "verify_failure_output": "AssertionError in test_specs",
            }
        ),
        [lesson],
    )
    assert "Auto-Fix Round 1" in autofix_prompt
    assert "Missing empty string check" in autofix_prompt
    assert "AssertionError in test_specs" in autofix_prompt


def test_codex_runner_error_handling_on_nonzero_exit_and_bad_json(tmp_path: Path) -> None:
    spec = _sample_spec()

    def nonzero_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 2, stdout="", stderr="codex CLI crashed")

    runner_fail = CodexRunner(codex_bin="codex", runner_fn=nonzero_runner)
    with pytest.raises(RunnerExecutionError, match="codex CLI crashed"):
        runner_fail.run_coding(
            CodingRequest(
                run_id="run-001",
                spec=spec,
                worktree_path=tmp_path,
                base_sha="0" * 40,
            ),
            [],
        )

    def bad_json_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv, 0, stdout='{"type":"message","text":"not json verdict"}\n', stderr=""
        )

    runner_bad_json = CodexRunner(codex_bin="codex", runner_fn=bad_json_runner)
    with pytest.raises(RunnerExecutionError, match="valid JSON verdict"):
        runner_bad_json.run_review(
            ReviewRequest(
                run_id="run-001",
                spec=spec,
                worktree_path=tmp_path,
                base_sha="0" * 40,
                head_sha="1" * 40,
                diff_text="+pass",
            )
        )


def test_truncate_utf8_bytes_respects_multibyte_and_newline_boundaries() -> None:
    text, truncated, omitted = _truncate_utf8_bytes("hello\nworld", 64)
    assert text == "hello\nworld"
    assert truncated is False
    assert omitted == 0

    # Prefers newline boundary when available
    text, truncated, omitted = _truncate_utf8_bytes("first line\nsecond very long line", 22)
    assert text == "first line"
    assert truncated is True
    assert omitted == len(b"\nsecond very long line")

    # Never splits multi-byte UTF-8 characters (3-byte CJK & 4-byte emoji)
    multibyte = "中" * 10 + "🚀" * 10
    for limit in (1, 2, 3, 4, 5, 10, 31, 32, 33, 35):
        out, was_cut, omitted_bytes = _truncate_utf8_bytes(multibyte, limit)
        assert was_cut is True
        encoded_out = out.encode("utf-8")
        assert len(encoded_out) <= limit
        assert encoded_out.decode("utf-8") == out
        assert len(encoded_out) + omitted_bytes == len(multibyte.encode("utf-8"))


def test_build_review_prompt_bounds_oversized_diff_and_spec_with_git_hint(tmp_path: Path) -> None:
    base_sha = "a" * 40
    head_sha = "b" * 40
    spec = _sample_spec()

    # Small diff is embedded verbatim with Base/Head SHAs and no truncation footer
    small_diff = "--- a/forgecruise/specs.py\n+++ b/forgecruise/specs.py\n@@ -1 +1 @@\n-old\n+new"
    small_prompt = build_review_prompt(
        ReviewRequest(
            run_id="run-small",
            spec=spec,
            worktree_path=tmp_path,
            base_sha=base_sha,
            head_sha=head_sha,
            diff_text=small_diff,
            changed_files=["forgecruise/specs.py"],
        )
    )
    assert f"- Base SHA: `{base_sha}`" in small_prompt
    assert f"- Head SHA: `{head_sha}`" in small_prompt
    assert small_diff in small_prompt
    assert "Diff truncated" not in small_prompt

    # Oversized 220 KiB multi-byte UTF-8 diff stays <= MAX_CLI_PROMPT_BYTES with git diff hint
    huge_diff_line = "+# 中文测试行 🚀 " + ("x" * 100) + "\n"
    huge_diff = huge_diff_line * 2000
    assert len(huge_diff.encode("utf-8")) > 200 * 1024

    bounded_prompt = build_review_prompt(
        ReviewRequest(
            run_id="run-big-diff",
            spec=spec,
            worktree_path=tmp_path,
            base_sha=base_sha,
            head_sha=head_sha,
            diff_text=huge_diff,
            changed_files=["forgecruise/specs.py"],
        )
    )
    prompt_bytes = bounded_prompt.encode("utf-8")
    assert len(prompt_bytes) <= MAX_CLI_PROMPT_BYTES
    assert len(prompt_bytes) > MAX_REVIEW_DIFF_BYTES // 2
    assert f"- Base SHA: `{base_sha}`" in bounded_prompt
    assert f"- Head SHA: `{head_sha}`" in bounded_prompt
    assert f"git diff {base_sha} {head_sha} -- <file>" in bounded_prompt
    assert "Respond with a JSON object matching:" in bounded_prompt
    assert "Active Engineering Lessons" not in bounded_prompt
    assert "lessons" not in inspect.signature(build_review_prompt).parameters

    # Oversized 220 KiB Spec body + 220 KiB diff still stays <= MAX_CLI_PROMPT_BYTES
    huge_spec = spec.model_copy(
        update={"body_markdown": ("## Detail\n中文需求说明 " + ("s" * 100) + "\n") * 2000}
    )
    assert len(huge_spec.body_markdown.encode("utf-8")) > 200 * 1024
    bounded_both = build_review_prompt(
        ReviewRequest(
            run_id="run-big-both",
            spec=huge_spec,
            worktree_path=tmp_path,
            base_sha=base_sha,
            head_sha=head_sha,
            diff_text=huge_diff,
            changed_files=["forgecruise/specs.py"],
        )
    )
    assert len(bounded_both.encode("utf-8")) <= MAX_CLI_PROMPT_BYTES
    assert f"git diff {base_sha} {head_sha} -- <file>" in bounded_both
    assert "Respond with a JSON object matching:" in bounded_both


def test_build_coding_prompt_bounds_oversized_verify_output_and_spec(tmp_path: Path) -> None:
    spec = _sample_spec()
    lesson = _sample_lesson()
    verify_line = "FAILED tests/test_huge.py::test_case — 中文报错 💥 " + ("e" * 100) + "\n"
    huge_verify_log = verify_line * 2000
    assert len(huge_verify_log.encode("utf-8")) > 200 * 1024

    coding_req = CodingRequest(
        run_id="run-autofix-big",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
        round_num=1,
        is_autofix=True,
        verify_failure_output=huge_verify_log,
    )
    prompt = build_coding_prompt(coding_req, [lesson])
    assert len(prompt.encode("utf-8")) <= MAX_CLI_PROMPT_BYTES
    assert "LES-001" in prompt
    assert "Verification output truncated" in prompt
    assert "Apply surgical edits directly inside the current worktree." in prompt

    # Oversized spec + oversized verify output also stays strictly bounded
    huge_spec = spec.model_copy(
        update={"body_markdown": ("## Spec line\n" + ("m" * 120) + "\n") * 2000}
    )
    prompt_both = build_coding_prompt(
        coding_req.model_copy(update={"spec": huge_spec}),
        [lesson],
    )
    assert len(prompt_both.encode("utf-8")) <= MAX_CLI_PROMPT_BYTES
    assert "Apply surgical edits directly inside the current worktree." in prompt_both


def test_codex_runner_calibrated_delta_verify_prompt_and_evidence_parsing(
    tmp_path: Path,
) -> None:
    spec = _sample_spec()
    prior_finding = ReviewFinding(
        id="run-001-r0-f1",
        run_id="run-001",
        round_num=0,
        severity=FindingSeverity.BLOCKER,
        category="correctness",
        file_path="forgecruise/specs.py",
        line=42,
        title="Missing empty string check",
        detail="Empty input raises KeyError.",
        evidence_trace="forgecruise/specs.py:42 -> parse('') -> KeyError",
    )

    delta_req = ReviewRequest(
        run_id="run-001",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        prev_head_sha="b" * 40,
        head_sha="c" * 40,
        round_num=1,
        diff_text="--- full diff omitted in delta mode ---",
        changed_files=["forgecruise/specs.py", "forgecruise/untouched.py"],
        review_mode=ReviewMode.DELTA_VERIFY,
        delta_diff_text=(
            "--- a/forgecruise/specs.py\n+++ b/forgecruise/specs.py\n@@ -1 +1 @@\n-old\n+new\n"
        ),
        delta_changed_files=["forgecruise/specs.py"],
        prior_findings=[prior_finding],
    )
    prompt = build_review_prompt(delta_req)
    assert "findings: []" in prompt
    assert "Objective Blocking Severity Contract" in prompt
    assert "Frozen Issue Ledger" in prompt
    assert "run-001-r0-f1" in prompt
    assert f"- Prev Head SHA: `{'b' * 40}`" in prompt
    assert "Delta changed files: `forgecruise/specs.py`" in prompt
    assert "--- a/forgecruise/specs.py" in prompt
    assert "full diff omitted in delta mode" not in prompt
    assert "Active Engineering Lessons" not in prompt

    captured: list[list[str]] = []

    def fake_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append(list(argv))
        verdict = {
            "summary": "Prior finding still present.",
            "findings": [
                {
                    "severity": "blocker",
                    "category": "correctness",
                    "file_path": "forgecruise/specs.py",
                    "line": 42,
                    "title": "Missing empty string check",
                    "detail": "Still unhandled.",
                    "evidence_trace": "forgecruise/specs.py:42 -> empty str -> KeyError",
                    "spec_clause": "Goal: Handle empty YAML safely",
                    "origin_finding_id": "run-001-r0-f1",
                }
            ],
        }
        jsonl = json.dumps({"type": "message", "text": json.dumps(verdict)})
        return subprocess.CompletedProcess(argv, 0, stdout=f"{jsonl}\n", stderr="")

    runner = CodexRunner(codex_bin="codex", runner_fn=fake_runner)
    res = runner.run_review(delta_req)
    assert res.passed is False
    assert len(res.findings) == 1
    finding = res.findings[0]
    assert finding.evidence_trace == "forgecruise/specs.py:42 -> empty str -> KeyError"
    assert finding.spec_clause == "Goal: Handle empty YAML safely"
    assert finding.origin_finding_id == "run-001-r0-f1"
    assert "Active Engineering Lessons" not in captured[0][-1]


def test_codex_runner_shard_and_skeptic_verify_prompts_and_verdict_parsing(
    tmp_path: Path,
) -> None:
    spec = _sample_spec()

    shard_req = ReviewRequest(
        run_id="run-shard",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        head_sha="b" * 40,
        round_num=0,
        diff_text="diff --git a/forgecruise/specs.py b/forgecruise/specs.py\n+x = 1\n",
        changed_files=["forgecruise/specs.py"],
        review_mode=ReviewMode.SHARD,
        shard_index=2,
        shard_total=4,
    )
    shard_prompt = build_review_prompt(shard_req)
    assert "Shard 2/4" in shard_prompt
    assert "Shard assigned files: `forgecruise/specs.py`" in shard_prompt
    assert "caller, import, or type context" in shard_prompt
    assert "Active Engineering Lessons" not in shard_prompt

    candidate = ReviewFinding(
        id="run-shard-r0-f1",
        run_id="run-shard",
        round_num=0,
        severity=FindingSeverity.MAJOR,
        category="correctness",
        file_path="forgecruise/specs.py",
        line=12,
        title="Unchecked None payload",
        detail="Claimed None causes crash.",
        evidence_trace="forgecruise/specs.py:12 -> parse(None)",
    )
    skeptic_req = ReviewRequest(
        run_id="run-shard",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        head_sha="b" * 40,
        round_num=0,
        diff_text="+if not payload:\n+    return {}\n",
        changed_files=["forgecruise/specs.py"],
        review_mode=ReviewMode.SKEPTIC_VERIFY,
        prior_findings=[candidate],
    )
    skeptic_prompt = build_review_prompt(skeptic_req)
    assert "adversarial false-positive verifier" in skeptic_prompt
    assert "run-shard-r0-f1" in skeptic_prompt
    assert '"verdicts"' in skeptic_prompt
    assert "Active Engineering Lessons" not in skeptic_prompt
    assert "LES-001" not in skeptic_prompt

    # Reusable verdict parser handles fenced JSON & null adjusted_severity
    parsed_summary, parsed_verdicts = _parse_skeptic_verdicts_json(
        '```json\n{"summary":"Refuted false positive","verdicts":['
        '{"finding_id":"run-shard-r0-f1","confirmed":false,"adjusted_severity":null,'
        '"rationale":"Guarded on line 10."}]}\n```'
    )
    assert parsed_summary == "Refuted false positive"
    assert len(parsed_verdicts) == 1
    assert parsed_verdicts[0].finding_id == "run-shard-r0-f1"
    assert parsed_verdicts[0].confirmed is False
    assert parsed_verdicts[0].adjusted_severity is None
    assert parsed_verdicts[0].rationale == "Guarded on line 10."

    with pytest.raises(RunnerExecutionError, match="valid JSON verdicts"):
        _parse_skeptic_verdicts_json("not valid json")

    def fake_skeptic_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        payload = {
            "summary": "1 finding refuted",
            "verdicts": [
                {
                    "finding_id": "run-shard-r0-f1",
                    "confirmed": False,
                    "adjusted_severity": "minor",
                    "rationale": "Guard already handles empty payload.",
                }
            ],
        }
        jsonl = json.dumps({"type": "message", "text": json.dumps(payload)})
        return subprocess.CompletedProcess(argv, 0, stdout=f"{jsonl}\n", stderr="")

    runner = CodexRunner(codex_bin="codex", runner_fn=fake_skeptic_runner)
    res = runner.run_review(skeptic_req)
    assert res.findings == []
    assert len(res.verdicts) == 1
    assert res.verdicts[0].finding_id == "run-shard-r0-f1"
    assert res.verdicts[0].confirmed is False
    assert res.verdicts[0].adjusted_severity == FindingSeverity.MINOR


def test_codex_runner_decoupled_timeouts_per_request_override_and_timeout_error(
    tmp_path: Path,
) -> None:
    spec = _sample_spec()
    observed_timeouts: list[int] = []

    def fake_runner(
        argv: list[str],
        *,
        timeout: int,
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        observed_timeouts.append(timeout)
        if "--sandbox" in argv:
            jsonl = json.dumps(
                {"type": "message", "text": json.dumps({"summary": "ok", "findings": []})}
            )
            return subprocess.CompletedProcess(argv, 0, stdout=f"{jsonl}\n", stderr="")
        jsonl = json.dumps({"type": "message", "text": "done"})
        return subprocess.CompletedProcess(argv, 0, stdout=f"{jsonl}\n", stderr="")

    # Default decoupled timeouts: coding=1800, review=900
    default_runner = CodexRunner(codex_bin="codex", runner_fn=fake_runner)
    assert default_runner.coding_timeout_sec == 1800
    assert default_runner.review_timeout_sec == 900
    assert default_runner.timeout_sec == 1800

    coding_req = CodingRequest(
        run_id="run-t",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
    )
    review_req = ReviewRequest(
        run_id="run-t",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
        head_sha="1" * 40,
        diff_text="+x = 1\n",
    )
    default_runner.run_coding(coding_req, [])
    default_runner.run_review(review_req)
    assert observed_timeouts == [1800, 900]

    # Legacy timeout_sec acts as fallback when stage timeouts are omitted
    legacy_runner = CodexRunner(codex_bin="codex", timeout_sec=600, runner_fn=fake_runner)
    assert legacy_runner.coding_timeout_sec == 600
    assert legacy_runner.review_timeout_sec == 600
    assert legacy_runner.timeout_sec == 600

    # Explicit stage timeouts & per-request overrides
    custom_runner = CodexRunner(
        codex_bin="codex",
        coding_timeout_sec=2400,
        review_timeout_sec=1200,
        runner_fn=fake_runner,
    )
    observed_timeouts.clear()
    custom_runner.run_coding(coding_req, [])
    custom_runner.run_review(review_req)
    custom_runner.run_coding(coding_req.model_copy(update={"timeout_sec": 300}), [])
    custom_runner.run_review(review_req.model_copy(update={"timeout_sec": 180}))
    assert observed_timeouts == [2400, 1200, 300, 180]

    # subprocess.TimeoutExpired -> typed RunnerTimeoutError with bounded partial_output
    def timeout_runner(argv: list[str], *, timeout: int, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(
            cmd=argv,
            timeout=timeout,
            output=b"partial stdout progress " + (b"x" * 3000),
            stderr=b"stderr diagnostic",
        )

    runner_timeout = CodexRunner(
        codex_bin="codex",
        coding_timeout_sec=120,
        runner_fn=timeout_runner,
    )
    with pytest.raises(RunnerTimeoutError) as exc_info:
        runner_timeout.run_coding(coding_req, [])
    err = exc_info.value
    assert isinstance(err, RunnerExecutionError)
    assert err.timeout_sec == 120
    assert err.elapsed_ms >= 0
    assert "partial stdout progress" in err.partial_output
    assert "[truncated]" in err.partial_output


def test_build_coding_prompt_continuation_section_and_strict_byte_bounding(
    tmp_path: Path,
) -> None:
    spec = _sample_spec()
    lesson = _sample_lesson()

    base_req = CodingRequest(
        run_id="run-cont",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
        round_num=0,
        continuation_attempt=1,
        continuation_context="- `forgecruise/specs.py` (+42/-5)\nPartial output excerpt",
    )
    prompt = build_coding_prompt(base_req, [lesson])
    assert "## Continuation Attempt 1 (Previous Turn Timed Out With Progress)" in prompt
    assert "Preserve existing valid worktree edits" in prompt
    assert "forgecruise/specs.py" in prompt
    assert "Apply surgical edits directly inside the current worktree." in prompt

    # Oversized spec + verify output + continuation_context stays <= MAX_CLI_PROMPT_BYTES
    huge_spec = spec.model_copy(
        update={"body_markdown": ("## Requirement\n中文说明 " + ("s" * 120) + "\n") * 1500}
    )
    huge_verify = ("FAILED test_case — " + ("v" * 120) + "\n") * 1500
    huge_cont = ("- `app/file.py` (+10/-2) 进展 " + ("c" * 120) + "\n") * 1500
    bounded = build_coding_prompt(
        CodingRequest(
            run_id="run-cont-huge",
            spec=huge_spec,
            worktree_path=tmp_path,
            base_sha="0" * 40,
            round_num=1,
            is_autofix=True,
            verify_failure_output=huge_verify,
            continuation_attempt=2,
            continuation_context=huge_cont,
        ),
        [lesson],
    )
    assert len(bounded.encode("utf-8")) <= MAX_CLI_PROMPT_BYTES
    assert "## Continuation Attempt 2 (Previous Turn Timed Out With Progress)" in bounded
    assert "Continuation context truncated" in bounded
    assert "Apply surgical edits directly inside the current worktree." in bounded
