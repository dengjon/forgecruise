"""Shared Coding, Auto-Fix, Review, Skeptic, and PoC prompt builders for AgentRunners."""

from __future__ import annotations

from collections.abc import Callable

from forgecruise.models import (
    CodingRequest,
    Lesson,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
)
from forgecruise.runners.base import (
    MAX_CLI_PROMPT_BYTES,
    MAX_REVIEW_DIFF_BYTES,
    _allocate_section_budgets,
    _continuation_truncation_note,
    _hard_bound_preserving_footer,
    _poc_reproducer_truncation_note,
    _spec_truncation_note,
    _truncate_section_with_note,
    _truncate_utf8_bytes,
    _utf8_len,
    _verify_truncation_note,
)


def _review_diff_note(base_sha: str, head_sha: str) -> Callable[[int, int], str]:
    def _build(omitted_bytes: int, total_bytes: int) -> str:
        return (
            f"[Diff truncated: omitted {omitted_bytes} of {total_bytes} UTF-8 bytes to stay "
            f"within CLI argument limits. Inspect omitted changes inside the read-only worktree "
            f"with: `git diff {base_sha} {head_sha} -- <file>`]"
        )

    return _build


def _assemble_coding_prompt(
    *,
    header_lines: list[str],
    spec_text: str,
    spec_note: str | None,
    lessons_lines: list[str],
    autofix_header_lines: list[str],
    has_poc_reproducers: bool,
    poc_text: str,
    poc_note: str | None,
    has_verify_output: bool,
    verify_text: str,
    verify_note: str | None,
    continuation_header_lines: list[str],
    has_continuation_context: bool,
    continuation_text: str,
    continuation_note: str | None,
    footer_line: str,
) -> str:
    lines = [
        *header_lines,
        "",
        "## Spec Contract",
        spec_text,
    ]
    if spec_note:
        lines.append(spec_note)
    lines.extend(lessons_lines)
    lines.extend(autofix_header_lines)
    if has_poc_reproducers:
        lines.extend(
            [
                "",
                "### Confirmed Failing PoC Reproducer",
                (
                    "The following blocking finding(s) were reproduced with failing PoC tests in "
                    "an isolated sandbox. Fix the underlying defect so these reproducer tests "
                    "pass:"
                ),
                poc_text,
            ]
        )
        if poc_note:
            lines.append(poc_note)
    if has_verify_output:
        lines.extend(
            [
                "Verification failed with output:",
                "```text",
                verify_text,
                "```",
            ]
        )
        if verify_note:
            lines.append(verify_note)
    lines.extend(continuation_header_lines)
    if has_continuation_context:
        lines.append(continuation_text)
        if continuation_note:
            lines.append(continuation_note)
    lines.extend(["", footer_line])
    return "\n".join(lines)


def _assemble_review_prompt(
    *,
    header: str,
    rubric: str,
    spec_text: str,
    spec_note: str | None,
    ledger_section: str,
    diff_heading: str,
    diff_text: str,
    diff_note: str | None,
    footer: str,
) -> str:
    lines = [
        header,
        "",
        rubric,
        "",
        "## Spec Contract",
        spec_text,
    ]
    if spec_note:
        lines.append(spec_note)
    if ledger_section:
        lines.extend(["", ledger_section])
    lines.extend(
        [
            "",
            diff_heading,
            "```diff",
            diff_text,
            "```",
        ]
    )
    if diff_note:
        lines.append(diff_note)
    lines.extend(["", footer])
    return "\n".join(lines)


def build_coding_prompt(
    request: CodingRequest,
    lessons: list[Lesson],
    *,
    max_prompt_bytes: int = MAX_CLI_PROMPT_BYTES,
) -> str:
    """Build Coding / Auto-Fix prompt including Spec boundaries and scoped active Lessons."""
    allowed_str = ", ".join(request.spec.allowed_paths) or "(unrestricted outside protected_paths)"
    header_lines = [
        f"# ForgeCruise Coding Task — {request.spec.id}: {request.spec.title}",
        f"- Kind: `{request.spec.kind.value}`",
        f"- Allowed Paths: `{allowed_str}`",
    ]

    lessons_lines: list[str] = []
    if lessons:
        lessons_lines.extend(["", "## Active Engineering Lessons"])
        for lesson in lessons:
            lessons_lines.append(f"### {lesson.id}: {lesson.title}")
            lessons_lines.append(f"- Cue: {lesson.cue}")
            lessons_lines.append(f"- Guidance: {lesson.guidance}")
            if lesson.counterexample:
                lessons_lines.append(f"- Counterexample to avoid: {lesson.counterexample}")

    autofix_header_lines: list[str] = []
    confirmed_poc_blocks: list[str] = []
    if request.is_autofix:
        autofix_header_lines.extend(["", f"## Auto-Fix Round {request.round_num}"])
        if request.prior_findings:
            autofix_header_lines.append("Resolve all blocking review findings below:")
            for finding in request.prior_findings:
                loc = f" ({finding.file_path}:{finding.line})" if finding.file_path else ""
                autofix_header_lines.append(
                    f"- [{finding.severity.value.upper()}] {finding.title}{loc}: {finding.detail}"
                )
                if (
                    finding.severity.blocks_merge
                    and finding.poc_status == "confirmed"
                    and finding.poc_test_excerpt.strip()
                ):
                    confirmed_poc_blocks.append(
                        f"#### [{finding.id}] {finding.title}{loc}\n"
                        f"{finding.poc_test_excerpt.strip()}"
                    )

    raw_poc = "\n\n".join(confirmed_poc_blocks).strip()
    has_poc_reproducers = bool(request.is_autofix and raw_poc)
    has_verify_output = bool(request.is_autofix and request.verify_failure_output)
    has_continuation = request.continuation_attempt > 0
    continuation_header_lines: list[str] = []
    if has_continuation:
        continuation_header_lines.extend(
            [
                "",
                (
                    f"## Continuation Attempt {request.continuation_attempt} "
                    "(Previous Turn Timed Out With Progress)"
                ),
                (
                    "The previous coding turn made real worktree progress before reaching "
                    "its timeout. Preserve existing valid worktree edits, avoid redoing "
                    "already completed files, and finish the remaining Acceptance Criteria "
                    "and tests."
                ),
            ]
        )

    raw_spec = request.spec.body_markdown.strip()
    raw_verify = request.verify_failure_output.strip() if has_verify_output else ""
    raw_continuation = request.continuation_context.strip() if has_continuation else ""
    has_continuation_context = bool(has_continuation and raw_continuation)
    footer_line = (
        "Apply surgical edits directly inside the current worktree. "
        "Do not edit spec contracts or unauthorized protected paths."
    )

    prompt = _assemble_coding_prompt(
        header_lines=header_lines,
        spec_text=raw_spec,
        spec_note=None,
        lessons_lines=lessons_lines,
        autofix_header_lines=autofix_header_lines,
        has_poc_reproducers=has_poc_reproducers,
        poc_text=raw_poc,
        poc_note=None,
        has_verify_output=has_verify_output,
        verify_text=raw_verify,
        verify_note=None,
        continuation_header_lines=continuation_header_lines,
        has_continuation_context=has_continuation_context,
        continuation_text=raw_continuation,
        continuation_note=None,
        footer_line=footer_line,
    )
    if _utf8_len(prompt) <= max_prompt_bytes:
        return prompt

    empty_overhead = _utf8_len(
        _assemble_coding_prompt(
            header_lines=header_lines,
            spec_text="",
            spec_note=None,
            lessons_lines=lessons_lines,
            autofix_header_lines=autofix_header_lines,
            has_poc_reproducers=has_poc_reproducers,
            poc_text="",
            poc_note=None,
            has_verify_output=has_verify_output,
            verify_text="",
            verify_note=None,
            continuation_header_lines=continuation_header_lines,
            has_continuation_context=has_continuation_context,
            continuation_text="",
            continuation_note=None,
            footer_line=footer_line,
        )
    )
    remaining = max(0, max_prompt_bytes - empty_overhead)

    section_specs: list[tuple[str, str, Callable[[int, int], str]]] = [
        ("spec", raw_spec, _spec_truncation_note)
    ]
    if has_poc_reproducers:
        section_specs.append(("poc", raw_poc, _poc_reproducer_truncation_note))
    if has_verify_output:
        section_specs.append(("verify", raw_verify, _verify_truncation_note))
    if has_continuation_context:
        section_specs.append(("continuation", raw_continuation, _continuation_truncation_note))

    totals = [_utf8_len(text) for _name, text, _note_fn in section_specs]
    budgets = _allocate_section_budgets(totals, remaining)
    truncated_sections: dict[str, tuple[str, str | None]] = {}
    for (name, text, note_fn), budget in zip(section_specs, budgets, strict=True):
        truncated_sections[name] = _truncate_section_with_note(text, budget, note_fn)

    spec_text, spec_note = truncated_sections["spec"]
    poc_text, poc_note = truncated_sections.get("poc", ("", None))
    verify_text, verify_note = truncated_sections.get("verify", ("", None))
    continuation_text, continuation_note = truncated_sections.get("continuation", ("", None))

    bounded = _assemble_coding_prompt(
        header_lines=header_lines,
        spec_text=spec_text,
        spec_note=spec_note,
        lessons_lines=lessons_lines,
        autofix_header_lines=autofix_header_lines,
        has_poc_reproducers=has_poc_reproducers,
        poc_text=poc_text,
        poc_note=poc_note,
        has_verify_output=has_verify_output,
        verify_text=verify_text,
        verify_note=verify_note,
        continuation_header_lines=continuation_header_lines,
        has_continuation_context=has_continuation_context,
        continuation_text=continuation_text,
        continuation_note=continuation_note,
        footer_line=footer_line,
    )
    return _hard_bound_preserving_footer(bounded, footer_line, max_prompt_bytes)


def _format_prior_findings_ledger(prior_findings: list[ReviewFinding]) -> str:
    lines = ["## Frozen Issue Ledger (Prior Blocking Findings)"]
    if not prior_findings:
        lines.append(
            "(none — verify that the Auto-Fix delta below introduces no new blocking regressions)"
        )
        return "\n".join(lines)
    lines.append(
        "Audit strictly whether each finding below is resolved. If still unresolved, emit it "
        "with `origin_finding_id` set to the matching ledger ID:"
    )
    for finding in prior_findings:
        loc = ""
        if finding.file_path:
            loc = (
                f" ({finding.file_path}:{finding.line})"
                if finding.line is not None
                else f" ({finding.file_path})"
            )
        lines.append(
            f"- [{finding.id}] [{finding.severity.value.upper()}] "
            f"[{finding.category}] {finding.title}{loc}: {finding.detail}"
        )
        if finding.evidence_trace:
            lines.append(f"  Evidence trace: {finding.evidence_trace}")
    return "\n".join(lines)


def _format_candidate_findings_for_skeptic(candidates: list[ReviewFinding]) -> str:
    lines = ["## Candidate Findings to Audit"]
    if not candidates:
        lines.append("(none)")
        return "\n".join(lines)
    lines.append(
        "Adversarially verify each candidate finding below against the read-only worktree "
        "and the Spec Contract. Emit one verdict entry per `finding_id`:"
    )
    for finding in candidates:
        loc = ""
        if finding.file_path:
            loc = (
                f" ({finding.file_path}:{finding.line})"
                if finding.line is not None
                else f" ({finding.file_path})"
            )
        lines.append(
            f"- finding_id=`{finding.id}` [{finding.severity.value.upper()}] "
            f"[{finding.category}] {finding.title}{loc}: {finding.detail}"
        )
        if finding.evidence_trace:
            lines.append(f"  Claimed evidence_trace: {finding.evidence_trace}")
        if finding.spec_clause:
            lines.append(f"  Claimed spec_clause: {finding.spec_clause}")
    return "\n".join(lines)


def _format_findings_for_poc_generation(candidates: list[ReviewFinding]) -> str:
    lines = ["## Blocking Findings Requiring Executable PoC Reproducers"]
    if not candidates:
        lines.append("(none)")
        return "\n".join(lines)
    lines.append(
        "For each blocking finding below, inspect the read-only worktree and propose a "
        "minimal reproducer test that fails on the current unfixed code (or set "
        "`repro_possible: false` if the claimed defect cannot be reproduced). Emit one "
        "proposal entry per `finding_id`:"
    )
    for finding in candidates:
        loc = ""
        if finding.file_path:
            loc = (
                f" ({finding.file_path}:{finding.line})"
                if finding.line is not None
                else f" ({finding.file_path})"
            )
        lines.append(
            f"- finding_id=`{finding.id}` [{finding.severity.value.upper()}] "
            f"[{finding.category}] {finding.title}{loc}: {finding.detail}"
        )
        if finding.evidence_trace:
            lines.append(f"  Claimed evidence_trace: {finding.evidence_trace}")
        if finding.spec_clause:
            lines.append(f"  Claimed spec_clause: {finding.spec_clause}")
    return "\n".join(lines)


def build_review_prompt(
    request: ReviewRequest,
    *,
    max_diff_bytes: int = MAX_REVIEW_DIFF_BYTES,
    max_prompt_bytes: int = MAX_CLI_PROMPT_BYTES,
) -> str:
    """Build epistemically isolated Independent Reviewer prompt (strictly zero lessons)."""
    is_delta = request.review_mode == ReviewMode.DELTA_VERIFY
    is_shard = request.review_mode == ReviewMode.SHARD
    is_skeptic = request.review_mode == ReviewMode.SKEPTIC_VERIFY
    is_poc = request.review_mode == ReviewMode.POC_GENERATION
    shard_idx = request.shard_index or 1
    shard_tot = request.shard_total or 1
    changed_str = ", ".join(request.changed_files) or "(none)"
    delta_changed_str = ", ".join(request.delta_changed_files) or "(none)"
    prev_sha = request.prev_head_sha or request.base_sha

    def _build_header(changed_display: str, delta_display: str) -> str:
        if is_poc:
            return "\n".join(
                [
                    f"# Independent PoC Reproducer Generator — {request.spec.id}: "
                    f"{request.spec.title}",
                    "You are an independent read-only PoC test author. Do NOT modify any files "
                    "in the worktree.",
                    f"- Review Mode: `{request.review_mode.value}` (round {request.round_num})",
                    f"- Base SHA: `{request.base_sha}`",
                    f"- Head SHA: `{request.head_sha}`",
                    f"- Changed files: `{changed_display}`",
                ]
            )
        if is_skeptic:
            return "\n".join(
                [
                    f"# Independent Skeptic Verifier — {request.spec.id}: {request.spec.title}",
                    "You are an independent read-only adversarial false-positive verifier.",
                    f"- Review Mode: `{request.review_mode.value}` (round {request.round_num})",
                    f"- Base SHA: `{request.base_sha}`",
                    f"- Head SHA: `{request.head_sha}`",
                    f"- Changed files: `{changed_display}`",
                ]
            )
        if is_shard:
            return "\n".join(
                [
                    f"# Independent Sharded Code Review (Shard {shard_idx}/{shard_tot}) — "
                    f"{request.spec.id}: {request.spec.title}",
                    "You are an independent read-only code reviewer inspecting "
                    f"Shard {shard_idx}/{shard_tot}.",
                    f"- Review Mode: `{request.review_mode.value}` "
                    f"(Shard {shard_idx}/{shard_tot}, round {request.round_num})",
                    f"- Base SHA: `{request.base_sha}`",
                    f"- Head SHA: `{request.head_sha}`",
                    f"- Shard assigned files: `{changed_display}`",
                ]
            )
        if is_delta:
            return "\n".join(
                [
                    f"# Independent Delta Verification Review — {request.spec.id}: "
                    f"{request.spec.title}",
                    "You are an independent read-only code reviewer performing a "
                    "frozen-scope delta verification.",
                    f"- Review Mode: `{request.review_mode.value}` (round {request.round_num})",
                    f"- Base SHA: `{request.base_sha}`",
                    f"- Prev Head SHA: `{prev_sha}`",
                    f"- Head SHA: `{request.head_sha}`",
                    f"- Delta changed files: `{delta_display}`",
                    f"- Changed files: `{changed_display}`",
                ]
            )
        return "\n".join(
            [
                f"# Independent Code Review — {request.spec.id}: {request.spec.title}",
                "You are an independent read-only code reviewer.",
                f"- Base SHA: `{request.base_sha}`",
                f"- Head SHA: `{request.head_sha}`",
                f"- Changed files: `{changed_display}`",
            ]
        )

    if is_poc:
        rubric_lines = [
            "## Executable PoC Reproducer Mandate (No Repro, No Block)",
            "- Inspect the actual code in the read-only worktree for every blocking finding "
            "listed below. Never edit or create files in the worktree.",
            "- When the defect is real and reproducible, set `repro_possible: true` and return "
            "a minimal, self-contained, deterministic test (e.g. a pytest module at a safe "
            "relative POSIX path like `tests/test_poc_<slug>.py`) whose assertion or runtime "
            "failure proves the bug on unfixed code and will pass once fixed.",
            "- Never use `..`, absolute paths, or `.git/` in `rel_test_path`.",
            "- If the claimed bug is unreachable, already guarded, or cannot be reproduced, "
            "set `repro_possible: false` with concrete `rationale` explaining why.",
            "- Emit one proposal entry per candidate `finding_id`.",
        ]
    elif is_skeptic:
        rubric_lines = [
            "## Adversarial False-Positive Verification Mandate",
            "- Verify every candidate finding's factual premises directly against the actual "
            "code lines in the read-only worktree, checking callers, upstream guards, type "
            "invariants, and explicit Spec Contract clauses.",
            "- Challenge speculative, unreachable, already-guarded, or out-of-spec claims: "
            "set `confirmed: false` with concrete file:line or Spec rationale whenever a "
            "candidate finding is a false positive or mischaracterizes the code.",
            "- Confirm genuine defects (`confirmed: true`) only when the claimed failure path "
            "is demonstrably real; optionally set `adjusted_severity` to a strictly lower "
            "severity (`major|minor|nit`) if the real defect is non-blocking or overstated.",
            "- Never escalate severity upward, never fabricate new findings, and emit one "
            "verdict per candidate `finding_id`.",
        ]
    else:
        rubric_lines = [
            "## Review Rubric & Calibration",
            "- Zero-Findings Permission: Returning `findings: []` is the expected high-signal "
            "verdict when the diff satisfies the Spec without real defects; never invent "
            "speculative issues or unrequested requirements outside the Spec.",
            "- Objective Blocking Severity Contract:",
            "  - `blocker` / `major`: restrict strictly to reproducible runtime crashes, data "
            "corruption, security or path-boundary violations, concurrency/deadlock bugs, or "
            "explicit Spec contract violations.",
            "  - `minor` / `nit`: style preferences, naming suggestions, optional refactors, or "
            "speculative defensive checks (non-blocking).",
            "- Semi-Formal Evidence: For every `blocker` or `major` finding, populate "
            "`evidence_trace` with `file:line` premise + execution path + failure trigger "
            "(and `spec_clause` when citing a specific Spec requirement).",
        ]
        if is_shard:
            rubric_lines.append(
                f"- Shard Inspection Scope (Shard {shard_idx}/{shard_tot}): Inspect every line "
                "of the assigned shard diff thoroughly. Consult other files in the read-only "
                "worktree only as needed for caller, import, or type context; report findings "
                "anchored to this shard's assigned files."
            )
        if is_delta:
            rubric_lines.append(
                "- Frozen-Scope Delta Policy: Verify ONLY (1) whether items in the Frozen Issue "
                "Ledger are resolved (set `origin_finding_id` for unresolved items) and (2) "
                "whether the Auto-Fix delta introduced new blocking regressions in "
                "`Delta changed files`. Do NOT emit new `blocker` or `major` findings on "
                "untouched files outside the delta."
            )
    rubric = "\n".join(rubric_lines)

    header = _build_header(changed_str, delta_changed_str)
    if is_poc:
        ledger_section = _format_findings_for_poc_generation(request.prior_findings)
    elif is_skeptic:
        ledger_section = _format_candidate_findings_for_skeptic(request.prior_findings)
    elif is_delta:
        ledger_section = _format_prior_findings_ledger(request.prior_findings)
    else:
        ledger_section = ""

    use_delta_diff = is_delta or ((is_skeptic or is_poc) and bool(request.delta_diff_text.strip()))
    if use_delta_diff:
        diff_heading = f"## Auto-Fix Delta Diff (`{prev_sha}..{request.head_sha}`)"
    elif is_shard:
        diff_heading = f"## Shard {shard_idx}/{shard_tot} Unified Diff"
    else:
        diff_heading = "## Unified Diff"

    if is_poc:
        footer = "\n".join(
            [
                "Respond with a JSON object matching:",
                '{"summary": "<concise PoC generation summary>", "poc_proposals": ['
                '{"finding_id": "<candidate finding id>", "repro_possible": true, '
                '"rel_test_path": "tests/test_poc_repro.py", '
                '"test_code": "def test_repro():\\n    ...", '
                '"test_cmd": null, '
                '"rationale": "<why this test reproduces or refutes the finding>"}]}',
            ]
        )
    elif is_skeptic:
        footer = "\n".join(
            [
                "Respond with a JSON object matching:",
                '{"summary": "<concise verification summary>", "verdicts": ['
                '{"finding_id": "<candidate finding id>", "confirmed": true, '
                '"adjusted_severity": "blocker|major|minor|nit"|null, '
                '"rationale": "<concrete code/spec evidence for confirming or refuting>"}]}',
            ]
        )
    else:
        footer = "\n".join(
            [
                "Respond with a JSON object matching:",
                '{"summary": "<concise verdict>", "findings": ['
                '{"severity": "blocker|major|minor|nit", '
                '"category": "correctness|security|boundary", '
                '"file_path": "path.py", "line": 1, "title": "...", "detail": "...", '
                '"evidence_trace": "path.py:1 premise -> execution path -> failure trigger", '
                '"spec_clause": "optional spec requirement", '
                '"origin_finding_id": "optional prior ledger finding id"}]}',
            ]
        )

    raw_spec = request.spec.body_markdown.strip()
    raw_diff = (request.delta_diff_text if use_delta_diff else request.diff_text).strip()
    raw_spec_total = _utf8_len(raw_spec)
    raw_diff_total = _utf8_len(raw_diff)
    diff_from_sha = prev_sha if use_delta_diff else request.base_sha
    diff_note_fn = _review_diff_note(diff_from_sha, request.head_sha)

    if raw_diff_total <= max_diff_bytes:
        diff_text, diff_note = raw_diff, None
    else:
        diff_text, _was_truncated, diff_omitted = _truncate_utf8_bytes(raw_diff, max_diff_bytes)
        diff_note = diff_note_fn(diff_omitted, raw_diff_total)

    prompt = _assemble_review_prompt(
        header=header,
        rubric=rubric,
        spec_text=raw_spec,
        spec_note=None,
        ledger_section=ledger_section,
        diff_heading=diff_heading,
        diff_text=diff_text,
        diff_note=diff_note,
        footer=footer,
    )
    if _utf8_len(prompt) <= max_prompt_bytes:
        return prompt

    empty_overhead = _utf8_len(
        _assemble_review_prompt(
            header=header,
            rubric=rubric,
            spec_text="",
            spec_note=None,
            ledger_section=ledger_section,
            diff_heading=diff_heading,
            diff_text="",
            diff_note=None,
            footer=footer,
        )
    )
    if empty_overhead > max_prompt_bytes and (
        _utf8_len(changed_str) > 128 or _utf8_len(delta_changed_str) > 128
    ):
        trimmed_changed, _, _ = _truncate_utf8_bytes(changed_str, 128)
        trimmed_delta, _, _ = _truncate_utf8_bytes(delta_changed_str, 128)
        changed_disp = (
            f"{trimmed_changed} ... (truncated)" if _utf8_len(changed_str) > 128 else changed_str
        )
        delta_disp = (
            f"{trimmed_delta} ... (truncated)"
            if _utf8_len(delta_changed_str) > 128
            else delta_changed_str
        )
        header = _build_header(changed_disp, delta_disp)
        empty_overhead = _utf8_len(
            _assemble_review_prompt(
                header=header,
                rubric=rubric,
                spec_text="",
                spec_note=None,
                ledger_section=ledger_section,
                diff_heading=diff_heading,
                diff_text="",
                diff_note=None,
                footer=footer,
            )
        )

    remaining = max(0, max_prompt_bytes - empty_overhead)
    worst_diff_note = _utf8_len(diff_note_fn(raw_diff_total, raw_diff_total)) + 1
    diff_desired = (
        raw_diff_total if raw_diff_total <= max_diff_bytes else max_diff_bytes + worst_diff_note
    )

    half = remaining // 2
    if raw_spec_total <= half:
        spec_budget = raw_spec_total
        diff_budget = min(diff_desired, remaining - spec_budget)
    elif diff_desired <= half:
        diff_budget = diff_desired
        spec_budget = remaining - diff_budget
    else:
        diff_budget = min(diff_desired, half)
        spec_budget = remaining - diff_budget

    spec_text, spec_note = _truncate_section_with_note(raw_spec, spec_budget, _spec_truncation_note)
    if raw_diff_total > max_diff_bytes or raw_diff_total > diff_budget:
        diff_body_budget = min(max_diff_bytes, max(0, diff_budget - worst_diff_note))
        diff_text, _was_truncated, diff_omitted = _truncate_utf8_bytes(raw_diff, diff_body_budget)
        diff_note = diff_note_fn(diff_omitted, raw_diff_total)
    else:
        diff_text, diff_note = raw_diff, None

    bounded = _assemble_review_prompt(
        header=header,
        rubric=rubric,
        spec_text=spec_text,
        spec_note=spec_note,
        ledger_section=ledger_section,
        diff_heading=diff_heading,
        diff_text=diff_text,
        diff_note=diff_note,
        footer=footer,
    )
    return _hard_bound_preserving_footer(bounded, footer, max_prompt_bytes)
