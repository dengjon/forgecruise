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
    DiffManifestEntry,
    FindingSeverity,
    Lesson,
    LessonStatus,
    ReasoningEffort,
    ReviewCompletionStatus,
    ReviewMode,
    ReviewRequest,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.runners._protocol import (
    ModelUnavailableError,
    RunnerExecutionError,
    RunnerTimeoutError,
    RunnerUnavailableError,
)
from forgecruise.runners.antigravity import (
    LEDGER_AUDIT_JSON_SCHEMA,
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


def _stream_json_stdout(result_envelope: dict[str, Any]) -> str:
    """Build realistic multi-line `agy --output-format stream-json` NDJSON output."""
    init_event = {
        "event": "init",
        "conversation_id": result_envelope.get("conversation_id", "conv-1"),
        "init": {"cwd": "/workspace", "tools": ["view_file"]},
    }
    step_event = {
        "event": "step_update",
        "step_update": {
            "conversation_id": result_envelope.get("conversation_id", "conv-1"),
            "step_index": 0,
            "state": "DONE",
            "step_type": "agent_response",
            "text_delta": str(result_envelope.get("response") or ""),
        },
    }
    result_event = {"event": "result", "result": result_envelope}
    return "\n".join(json.dumps(ev) for ev in (init_event, step_event, result_event)) + "\n"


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
            return subprocess.CompletedProcess(
                argv, 0, stdout=_stream_json_stdout(envelope), stderr=""
            )

        envelope = {
            "conversation_id": "conv-code-1",
            "status": "SUCCESS",
            "response": "Updated forgecruise/hosts/github.py with retry logic.\nAll tests pass.",
        }
        return subprocess.CompletedProcess(argv, 0, stdout=_stream_json_stdout(envelope), stderr="")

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
    assert coding_argv[coding_argv.index("--input-format") + 1] == "stream-json"
    assert coding_argv[coding_argv.index("--output-format") + 1] == "stream-json"
    assert "--dangerously-skip-permissions" in coding_argv
    assert "--model" in coding_argv
    assert "Gemini Neon (High)" in coding_argv
    assert "--effort" in coding_argv
    assert "high" in coding_argv
    assert "-p" not in coding_argv
    assert "--print" not in coding_argv
    assert "--" not in coding_argv
    assert "LES-009" not in " ".join(coding_argv)
    assert coding_stdin.endswith("\n")
    assert len(coding_stdin.splitlines()) == 1
    coding_payload = json.loads(coding_stdin)
    assert coding_payload["event"] == "user"
    assert "LES-009" in coding_payload["message"]["content"]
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
    assert review_argv[review_argv.index("--input-format") + 1] == "stream-json"
    assert review_argv[review_argv.index("--output-format") + 1] == "stream-json"
    assert "--sandbox" in review_argv
    assert "--json-schema" in review_argv
    assert REVIEW_JSON_SCHEMA in review_argv
    assert "--dangerously-skip-permissions" not in review_argv
    assert review_argv[review_argv.index("--model") + 1] == "Gemini Carbon (Medium)"
    assert review_argv[review_argv.index("--effort") + 1] == "medium"
    assert "-p" not in review_argv
    assert "--" not in review_argv
    assert review_stdin.endswith("\n")
    assert len(review_stdin.splitlines()) == 1
    review_payload = json.loads(review_stdin)
    assert review_payload["event"] == "user"
    assert "LES-009" not in review_payload["message"]["content"]
    assert "Active Engineering Lessons" not in review_payload["message"]["content"]
    assert "GH_TOKEN" not in review_env


def test_antigravity_runner_json_schemas_allow_null_on_nullable_fields() -> None:
    def _assert_all_required_keys_exist(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _assert_all_required_keys_exist(item)
            return
        if not isinstance(node, dict):
            return
        if "properties" in node and isinstance(node["properties"], dict):
            props = node["properties"]
            required = node.get("required", [])
            assert isinstance(required, list)
            missing = set(required) - set(props.keys())
            assert not missing, f"Schema requires keys absent from properties: {missing}"
            for prop_schema in props.values():
                _assert_all_required_keys_exist(prop_schema)
        for key, value in node.items():
            if key != "properties":
                _assert_all_required_keys_exist(value)

    review_schema = json.loads(REVIEW_JSON_SCHEMA)
    finding_props = review_schema["properties"]["findings"]["items"]["properties"]
    assert finding_props["title"] == {"type": "string"}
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
    _assert_all_required_keys_exist(review_schema)

    skeptic_schema = json.loads(SKEPTIC_VERIFY_JSON_SCHEMA)
    verdict_props = skeptic_schema["properties"]["verdicts"]["items"]["properties"]
    assert verdict_props["adjusted_severity"]["type"] == ["string", "null"]
    assert None in verdict_props["adjusted_severity"]["enum"]
    assert skeptic_schema["required"] == ["summary", "verdicts"]
    _assert_all_required_keys_exist(skeptic_schema)

    ledger_schema = json.loads(LEDGER_AUDIT_JSON_SCHEMA)
    assert ledger_schema["required"] == ["summary", "resolutions"]
    _assert_all_required_keys_exist(ledger_schema)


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
        return subprocess.CompletedProcess(argv, 0, stdout=_stream_json_stdout(payload), stderr="")

    runner_err = AntigravityRunner(agy_bin="agy", runner_fn=error_status_runner)
    with pytest.raises(RunnerExecutionError, match="schema mismatch"):
        runner_err.run_coding(req, [])

    def missing_result_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        init_only = json.dumps({"event": "init", "conversation_id": "conv-empty", "init": {}})
        return subprocess.CompletedProcess(argv, 0, stdout=init_only + "\n", stderr="")

    runner_missing = AntigravityRunner(agy_bin="agy", runner_fn=missing_result_runner)
    with pytest.raises(RunnerExecutionError, match="without a terminal result event"):
        runner_missing.run_coding(req, [])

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
        return subprocess.CompletedProcess(argv, 0, stdout=_stream_json_stdout(envelope), stderr="")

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
    wire_payload = json.loads(captured_stdins[0])
    assert wire_payload["event"] == "user"
    prompt_in = wire_payload["message"]["content"]
    assert len(prompt_in.encode("utf-8")) < 16 * 1024
    assert (
        f"git -c core.hooksPath=/dev/null diff --no-ext-diff --no-textconv --no-renames "
        f"{base_sha} {head_sha} -- <path>"
    ) in prompt_in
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

    # 1. Explicit `print timeout` diagnostic / finished_reason -> RunnerTimeoutError
    def agy_print_timeout(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout=_stream_json_stdout(
                {
                    "status": "ERROR",
                    "error": "print timeout after 900s",
                    "finished_reason": "print_timeout",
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


def test_antigravity_fix_004_ledger_audit_schema_terminal_event_and_no_shell(
    tmp_path: Path,
) -> None:
    spec = _sample_spec()
    captured: list[tuple[list[str], str]] = []

    def fake_ledger_runner(
        argv: list[str], *, input: str = "", **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        captured.append((list(argv), input))
        envelope = {
            "conversation_id": "conv-la",
            "status": "SUCCESS",
            "response": "{}",
            "structured_output": {
                "summary": "Ledger audited.",
                "resolutions": [
                    {
                        "finding_id": "run-1-r0-f1",
                        "status": "resolved",
                        "rationale": "Added retry guard.",
                        "anchors": [
                            {
                                "side": "head",
                                "file_path": "forgecruise/hosts/github.py",
                                "start_line": 1,
                                "end_line": 1,
                                "quote": "retry_guard()",
                            }
                        ],
                    }
                ],
            },
        }
        return subprocess.CompletedProcess(argv, 0, stdout=_stream_json_stdout(envelope), stderr="")

    runner = AntigravityRunner(
        agy_bin="agy",
        runner_fn=fake_ledger_runner,
        allow_shell_inspection=False,
    )
    huge_delta = ("+retry_line_" + ("y" * 100) + "\n") * 2000
    res = runner.run_review(
        ReviewRequest(
            run_id="run-la",
            spec=spec,
            worktree_path=tmp_path,
            base_sha="a" * 40,
            prev_head_sha="b" * 40,
            head_sha="c" * 40,
            round_num=1,
            diff_text=huge_delta,
            delta_diff_text=huge_delta,
            delta_changed_files=["forgecruise/hosts/github.py"],
            review_mode=ReviewMode.LEDGER_AUDIT,
        )
    )
    assert len(res.ledger_resolutions) == 1
    assert res.ledger_resolutions[0].finding_id == "run-1-r0-f1"
    argv, wire_stdin = captured[0]
    assert argv[argv.index("--json-schema") + 1] == LEDGER_AUDIT_JSON_SCHEMA
    prompt = json.loads(wire_stdin)["message"]["content"]
    assert "git diff " not in prompt
    assert "Shell/Bash commands are disabled" in prompt
    assert "Active Engineering Lessons" not in prompt

    # Wrong terminal NDJSON event after an earlier result event MUST fail closed!
    def wrong_terminal_event(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        lines = [
            json.dumps({"event": "init", "init": {}}),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": '{"summary":"stale","findings":[]}',
                    },
                }
            ),
            json.dumps({"event": "error", "error": "stream aborted"}),
        ]
        return subprocess.CompletedProcess(argv, 0, stdout="\n".join(lines) + "\n", stderr="")

    runner_bad_tail = AntigravityRunner(agy_bin="agy", runner_fn=wrong_terminal_event)
    with pytest.raises(RunnerExecutionError, match="without a terminal result event"):
        runner_bad_tail.run_review(
            ReviewRequest(
                run_id="run-bad-tail",
                spec=spec,
                worktree_path=tmp_path,
                base_sha="a" * 40,
                head_sha="b" * 40,
                diff_text="+x = 1\n",
            )
        )

    # Truncated outer JSON in response text MUST fail closed!
    def truncated_response(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        envelope = {
            "status": "SUCCESS",
            "response": '{"summary": "cut", "inner": {"findings": []}',
        }
        return subprocess.CompletedProcess(argv, 0, stdout=_stream_json_stdout(envelope), stderr="")

    runner_trunc = AntigravityRunner(agy_bin="agy", runner_fn=truncated_response)
    with pytest.raises(RunnerExecutionError):
        runner_trunc.run_review(
            ReviewRequest(
                run_id="run-trunc",
                spec=spec,
                worktree_path=tmp_path,
                base_sha="a" * 40,
                head_sha="b" * 40,
                diff_text="+x = 1\n",
            )
        )


def test_antigravity_runner_fix_005_max_inline_diff_bytes_and_exact_delivered_telemetry(
    tmp_path: Path,
) -> None:
    spec = _sample_spec()
    captured_prompts: list[str] = []

    def ok_runner(
        argv: list[str], *, input: str = "", **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        captured_prompts.append(json.loads(input)["message"]["content"])
        envelope = {
            "conversation_id": "conv-cov",
            "status": "SUCCESS",
            "response": '{"summary":"Clean.","findings":[]}',
            "structured_output": {"summary": "Clean.", "findings": []},
        }
        return subprocess.CompletedProcess(argv, 0, stdout=_stream_json_stdout(envelope), stderr="")

    runner = AntigravityRunner(agy_bin="agy", runner_fn=ok_runner, allow_shell_inspection=True)

    file_a = (
        "diff --git a/forgecruise/hosts/github.py b/forgecruise/hosts/github.py\n"
        "--- a/forgecruise/hosts/github.py\n"
        "+++ b/forgecruise/hosts/github.py\n"
        "@@ -1 +1,600 @@\n" + ("+# 日本語 " + ("x" * 70) + "\n") * 600
    )
    file_b = (
        "diff --git a/forgecruise/hosts/local.py b/forgecruise/hosts/local.py\n"
        "--- a/forgecruise/hosts/local.py\n"
        "+++ b/forgecruise/hosts/local.py\n"
        "@@ -1 +1,600 @@\n" + ("+# 🚀 " + ("y" * 70) + "\n") * 600
    )
    combined = file_a + file_b

    res_pinned = runner.run_review(
        ReviewRequest(
            run_id="run-agy-cov-1",
            spec=spec,
            worktree_path=tmp_path,
            base_sha="1" * 40,
            head_sha="2" * 40,
            diff_text=combined,
            changed_files=["forgecruise/hosts/github.py", "forgecruise/hosts/local.py"],
            diff_manifest=[
                DiffManifestEntry(
                    path="forgecruise/hosts/github.py",
                    change_kind="M",
                    added_lines=600,
                    deleted_lines=0,
                ),
                DiffManifestEntry(
                    path="forgecruise/hosts/local.py",
                    change_kind="M",
                    added_lines=600,
                    deleted_lines=0,
                ),
            ],
        )
    )
    assert res_pinned.passed is True
    assert res_pinned.truncated_bytes == 0
    assert res_pinned.wall_duration_ms is not None
    assert len(captured_prompts[-1].encode("utf-8")) < 16 * 1024
    assert "+# 日本語" not in captured_prompts[-1]
    assert "Diff truncated:" not in captured_prompts[-1]
    assert "forgecruise/hosts/github.py" in captured_prompts[-1]
    assert "+600/-0" in captured_prompts[-1]

    # Tool-less runner writes untruncated patch file outside worktree and fails closed on
    # explicit incomplete_reason in structured output
    seen_patches: list[Path] = []

    def incomplete_runner(
        argv: list[str], *, input: str = "", **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        prompt_text = json.loads(input)["message"]["content"]
        captured_prompts.append(prompt_text)
        for line in prompt_text.splitlines():
            if "Full Diff Patch File (read-only, outside worktree):" in line:
                p = Path(line.split("`")[1])
                seen_patches.append(p)
                assert p.read_text(encoding="utf-8") == combined
        envelope = {
            "conversation_id": "conv-inc",
            "status": "SUCCESS",
            "response": '{"summary":"Partial.","findings":[],"incomplete_reason":"Missing file."}',
            "structured_output": {
                "summary": "Partial.",
                "findings": [],
                "incomplete_reason": "Missing file.",
            },
        }
        return subprocess.CompletedProcess(argv, 0, stdout=_stream_json_stdout(envelope), stderr="")

    toolless = AntigravityRunner(
        agy_bin="agy", runner_fn=incomplete_runner, allow_shell_inspection=False
    )
    res_inc = toolless.run_review(
        ReviewRequest(
            run_id="run-agy-inc",
            spec=spec,
            worktree_path=tmp_path,
            base_sha="1" * 40,
            head_sha="2" * 40,
            diff_text=combined,
            changed_files=["forgecruise/hosts/github.py", "forgecruise/hosts/local.py"],
        )
    )
    assert res_inc.passed is False
    assert res_inc.completion_status == ReviewCompletionStatus.INCOMPLETE
    assert res_inc.incomplete_reason == "Missing file."
    assert len(seen_patches) == 1
    assert not seen_patches[0].exists()


def test_antigravity_runner_explicit_consent_metadata_and_factory_gating(tmp_path: Path) -> None:
    import sys

    from forgecruise.config import ConfigError, RunnerKind
    from forgecruise.detect import clear_runner_capability_cache
    from forgecruise.factory import build_runner

    clear_runner_capability_cache()
    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('1.6.4')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:] == ['--help']:\n"
        "    print('--dangerously-skip-permissions --sandbox')\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    # 1. AntigravityRunner always declares requires_explicit_consent=True
    runner = AntigravityRunner(agy_bin=str(fake_agy))
    assert AntigravityRunner.requires_explicit_consent is True
    assert runner.requires_explicit_consent is True
    assert "lessons" not in inspect.signature(runner.run_review).parameters

    caps = runner.probe_capabilities()
    assert caps.runner == "antigravity"
    assert caps.version == "1.6.4"
    assert caps.available is True
    assert caps.supports_readonly_review is True
    assert caps.requires_explicit_consent is True
    assert caps.coding_flags == ["--dangerously-skip-permissions"]
    assert caps.review_flags == ["--sandbox"]

    # Attempting to inject requires_explicit_consent=False still preserves True
    overridden = AntigravityRunner(
        agy_bin=str(fake_agy),
        capabilities=caps.model_copy(update={"requires_explicit_consent": False}),
    )
    assert overridden.probe_capabilities().requires_explicit_consent is True

    # 2. Factory enforces explicit consent for agy and forbids implicit mock / provider switching
    with pytest.raises(ConfigError, match="explicit user consent"):
        build_runner(RunnerKind.ANTIGRAVITY, explicit_consent=False)

    consented = build_runner(RunnerKind.ANTIGRAVITY, explicit_consent=True, capabilities=caps)
    assert isinstance(consented, AntigravityRunner)
    assert consented.probe_capabilities().requires_explicit_consent is True

    with pytest.raises(ConfigError, match="capability mismatch"):
        build_runner(RunnerKind.CODEX, capabilities=caps)

    with pytest.raises(ConfigError, match="refusing implicit fallback to mock"):
        build_runner("unsupported_runner")  # type: ignore[arg-type]

    # 3. Non-truncated read-only review with allow_shell_inspection=False omits git diff
    captured_prompts: list[str] = []

    def fake_review(
        argv: list[str], *, input: str = "", **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        captured_prompts.append(json.loads(input)["message"]["content"])
        envelope = {
            "status": "SUCCESS",
            "response": '{"summary":"Clean.","findings":[]}',
            "structured_output": {"summary": "Clean.", "findings": []},
        }
        return subprocess.CompletedProcess(argv, 0, stdout=_stream_json_stdout(envelope), stderr="")

    ro_runner = AntigravityRunner(
        agy_bin="agy",
        runner_fn=fake_review,
        allow_shell_inspection=False,
    )
    ro_res = ro_runner.run_review(
        ReviewRequest(
            run_id="run-ro",
            spec=_sample_spec(),
            worktree_path=tmp_path,
            base_sha="a" * 40,
            head_sha="b" * 40,
            diff_text="+safe = True\n",
            changed_files=["forgecruise/hosts/github.py"],
        )
    )
    assert ro_res.passed is True
    assert "Tool-Less Review Inspection Protocol" in captured_prompts[0]
    assert "git diff" not in captured_prompts[0]
    assert "Active Engineering Lessons" not in captured_prompts[0]


def test_antigravity_review_capability_probing_review_only_and_binary_spawn_guard(
    tmp_path: Path,
) -> None:
    """Antigravity run_review probes real binaries, accepts review-only CLIs, and guards spawn."""
    import sys
    from unittest.mock import Mock

    from forgecruise.detect import clear_runner_capability_cache

    clear_runner_capability_cache()
    spec = _sample_spec()
    review_req = ReviewRequest(
        run_id="run-agy-cap",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        head_sha="b" * 40,
        diff_text="+ok = True\n",
        changed_files=["forgecruise/hosts/github.py"],
    )

    # 1. Missing --sandbox raises RunnerUnavailableError without spawning review invocation
    no_sandbox_bin = tmp_path / "agy_no_sandbox.py"
    no_sandbox_bin.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('1.6.4')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:] == ['--help']:\n"
        "    print('--dangerously-skip-permissions')\n"
        "    sys.exit(0)\n"
        "sys.exit(99)\n",
        encoding="utf-8",
    )
    no_sandbox_bin.chmod(0o755)
    with pytest.raises(RunnerUnavailableError) as err_no_sb:
        AntigravityRunner(agy_bin=str(no_sandbox_bin)).run_review(review_req)
    assert err_no_sb.value.reason_code == "runner_unavailable"

    # 2. Review-only CLI (--sandbox present, --dangerously-skip-permissions absent) succeeds review
    review_only_bin = tmp_path / "agy_review_only.py"
    envelope_json = json.dumps(
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": '{"summary":"Review-only clean.","findings":[]}',
                "structured_output": {"summary": "Review-only clean.", "findings": []},
            },
        }
    )
    review_only_bin.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('1.6.5-ro')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:] == ['--help']:\n"
        "    print('--sandbox --json-schema')\n"
        "    sys.exit(0)\n"
        "assert '--sandbox' in sys.argv\n"
        f"print({envelope_json!r})\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    review_only_bin.chmod(0o755)
    ro_runner = AntigravityRunner(agy_bin=str(review_only_bin))
    ro_res = ro_runner.run_review(review_req)
    assert ro_res.passed is True
    assert ro_res.summary == "Review-only clean."

    # 3. Narrow binary disappearance vs missing cwd
    missing_agy = str(tmp_path / "deleted-agy")
    run_missing = Mock(side_effect=FileNotFoundError(2, "No such file or directory", missing_agy))
    with pytest.raises(RunnerUnavailableError) as err_bin:
        AntigravityRunner(agy_bin=missing_agy, runner_fn=run_missing)._invoke(
            [missing_agy], prompt="hi", cwd=tmp_path, timeout_sec=10
        )
    assert err_bin.value.reason_code == "binary_missing"

    missing_cwd = tmp_path / "missing-cwd"
    run_bad_cwd = Mock(
        side_effect=FileNotFoundError(2, "No such file or directory", str(missing_cwd))
    )
    with pytest.raises(RunnerExecutionError) as err_cwd:
        AntigravityRunner(agy_bin=str(review_only_bin), runner_fn=run_bad_cwd)._invoke(
            [str(review_only_bin)], prompt="hi", cwd=missing_cwd, timeout_sec=10
        )
    assert type(err_cwd.value) is RunnerExecutionError

    # 4. Structured envelope model_not_found -> ModelUnavailableError
    model_err_out = _stream_json_stdout(
        {"status": "ERROR", "error": {"code": "model_not_found", "message": "Request failed"}}
    )
    run_model_err = Mock(return_value=subprocess.CompletedProcess(["agy"], 0, model_err_out, ""))
    with pytest.raises(ModelUnavailableError) as err_mod:
        AntigravityRunner(runner_fn=run_model_err).run_review(review_req)
    assert err_mod.value.reason_code == "model_unavailable"


@pytest.mark.parametrize("response_text", ["", "{}", "Looks good, all fixed."])
def test_antigravity_and_codex_preserve_resolved_finding_ids_for_round1_reconciliation(
    tmp_path: Path, response_text: str
) -> None:
    """Antigravity structured_output and Codex JSON verdicts propagate `resolved_finding_ids`."""
    from forgecruise.models import FindingSeverity, ReviewFinding
    from forgecruise.review import reconcile_prior_findings
    from forgecruise.runners.codex import CodexRunner

    spec = _sample_spec()
    prior = ReviewFinding(
        id="run-1-r0-f1",
        run_id="run-1",
        round_num=0,
        severity=FindingSeverity.BLOCKER,
        category="correctness",
        file_path="forgecruise/hosts/github.py",
        line=12,
        title="Missing retry guard",
        detail="Retry loop lacks backoff.",
    )
    req = ReviewRequest(
        run_id="run-1",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        prev_head_sha="b" * 40,
        head_sha="c" * 40,
        round_num=1,
        review_mode=ReviewMode.DISCOVERY,
        scoped_followup=True,
        delta_changed_files=["forgecruise/hosts/github.py"],
        prior_findings=[prior],
    )

    def agy_structured_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        envelope = {
            "status": "SUCCESS",
            "response": response_text,
            "structured_output": {
                "summary": "Prior blocker fixed.",
                "incomplete_reason": None,
                "resolved_finding_ids": ["run-1-r0-f1"],
                "findings": [],
            },
        }
        return subprocess.CompletedProcess(argv, 0, stdout=_stream_json_stdout(envelope), stderr="")

    agy_res = AntigravityRunner(agy_bin="agy", runner_fn=agy_structured_runner).run_review(req)
    assert agy_res.resolved_finding_ids == ["run-1-r0-f1"]
    assert "resolved_finding_ids" in agy_res.model_fields_set
    retained, new_items, closed_ids, err = reconcile_prior_findings([prior], agy_res, round_num=1)
    assert err is None
    assert retained == []
    assert new_items == []
    assert closed_ids == ["run-1-r0-f1"]

    # Defense-in-depth fallback: nested NDJSON `result.structured_output` in output_log also parses
    nested_ndjson = _stream_json_stdout(
        {
            "status": "SUCCESS",
            "response": "",
            "structured_output": {
                "summary": "Fixed.",
                "resolved_finding_ids": ["run-1-r0-f1"],
                "findings": [],
            },
        }
    )
    from forgecruise.models import ReviewResult

    retained_fb, _, closed_fb, err_fb = reconcile_prior_findings(
        [prior],
        ReviewResult(summary="Fixed.", findings=[], output_log=nested_ndjson),
        round_num=1,
    )
    assert err_fb is None
    assert retained_fb == []
    assert closed_fb == ["run-1-r0-f1"]

    # CodexRunner JSON verdict also populates `resolved_finding_ids` directly
    def codex_json_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        payload = {
            "summary": "Fixed.",
            "incomplete_reason": None,
            "resolved_finding_ids": ["run-1-r0-f1"],
            "findings": [],
        }
        stdout = (
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": json.dumps(payload)},
                }
            )
            + "\n"
        )
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    codex_res = CodexRunner(codex_bin="codex", runner_fn=codex_json_runner).run_review(req)
    assert codex_res.resolved_finding_ids == ["run-1-r0-f1"]
    assert "resolved_finding_ids" in codex_res.model_fields_set
    retained_c, _, closed_c, err_c = reconcile_prior_findings([prior], codex_res, round_num=1)
    assert err_c is None
    assert retained_c == []
    assert closed_c == ["run-1-r0-f1"]


def test_ledger_audit_prompt_and_schema_stay_aligned(tmp_path: Path) -> None:
    """Legacy `ReviewMode.LEDGER_AUDIT` keeps prompt instructions aligned with `resolutions`."""
    from forgecruise.models import FindingSeverity, ReviewFinding
    from forgecruise.runners._protocol import build_review_prompt, review_json_schema_for_mode

    spec = _sample_spec()
    prior = ReviewFinding(
        id="run-1-r0-f1",
        run_id="run-1",
        round_num=0,
        severity=FindingSeverity.BLOCKER,
        file_path="forgecruise/hosts/github.py",
        line=12,
        title="Missing retry guard",
        detail="Retry loop lacks backoff.",
    )
    prompt = build_review_prompt(
        ReviewRequest(
            run_id="run-1",
            spec=spec,
            worktree_path=tmp_path,
            base_sha="a" * 40,
            prev_head_sha="b" * 40,
            head_sha="c" * 40,
            round_num=1,
            review_mode=ReviewMode.LEDGER_AUDIT,
            delta_changed_files=["forgecruise/hosts/github.py"],
            prior_findings=[prior],
        )
    )
    schema = json.loads(review_json_schema_for_mode(ReviewMode.LEDGER_AUDIT))
    assert "resolutions" in schema["properties"]
    assert '"resolutions":' in prompt
    assert '"resolved_finding_ids":' not in prompt
