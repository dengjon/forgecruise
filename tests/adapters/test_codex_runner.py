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
    ReviewRequest,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.runners.codex import (
    CodexRunner,
    RunnerExecutionError,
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
