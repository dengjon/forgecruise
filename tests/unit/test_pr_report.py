"""Unit tests for stdlib-only `forgecruise/pr_report.py` validator, parser, and renderer."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from forgecruise.config import PrReportConfig
from forgecruise.models import CodingRequest, ReviewRequest, SpecContract, SpecKind, SpecStatus
from forgecruise.pr_report import (
    CodingPrNotes,
    PromotionMemberRow,
    PrReportContext,
    compute_diff_summary,
    derive_risk_assessment,
    parse_coding_pr_notes,
    parse_spec_sections,
    render_promotion_pr_body_structured,
    render_structured_pr_body,
    validate_pr_body,
)
from forgecruise.runners._protocol import build_coding_prompt, build_review_prompt
from forgecruise.scaffold import render_pr_template

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_spec(**overrides: object) -> SpecContract:
    defaults: dict[str, object] = {
        "id": "FEAT-045",
        "title": "Add structured PR report template and renderer",
        "slug": "structured-pr-report",
        "kind": SpecKind.FEAT,
        "status": SpecStatus.READY,
        "target_branch": "main",
        "allowed_paths": ["forgecruise/pr_report.py"],
        "authorized_protected_paths": [".github/pull_request_template.md"],
        "body_markdown": (
            "## Goal\n"
            "Adopt an evidence-first 8-section PR report for human and autonomous PRs.\n\n"
            "## Scope & Non-Goals\n"
            "- In scope: PR validator and renderer.\n"
            "- Out of scope: Web UI changes.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Validator passes on rendered autonomous PR bodies.\n"
        ),
    }
    defaults.update(overrides)
    return SpecContract(**defaults)  # type: ignore[arg-type]


def test_validate_pr_body_accepts_complete_structured_report() -> None:
    body = """## Summary (ELI5)

Adds a fast PR description checker and upgrades autonomous PR bodies.

## Problem & Why

Previous autonomous PR bodies only contained two lines and omitted verification evidence.

## What Changed

- Added `forgecruise/pr_report.py` with stdlib-only validation and rendering.

## Visual Proof

N/A — CLI and backend only.

## Verification & Testing

- `pytest -q tests/unit/test_pr_report.py` passed.

## Performance

None, because `validate_pr_body` only runs once per PR webhook event in single-pass O(N) time.

## Risk & Rollback

**Level:** Low

- **Blast radius:** PR body text rendering and PR CI check only.
- **Rollback:** Plain `git revert <merge_sha>`.
"""
    res = validate_pr_body(body)
    assert res.ok is True
    assert res.errors == []


def test_validate_pr_body_rejects_unfilled_canonical_template() -> None:
    template = render_pr_template()
    repo_template = (REPO_ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
    assert template == repo_template

    res = validate_pr_body(template)
    assert res.ok is False
    assert len(res.errors) == 3
    joined = "\n".join(res.errors)
    assert "Problem & Why" in joined
    assert "Performance" in joined
    assert "Risk & Rollback" in joined


@pytest.mark.parametrize(
    "bad_answer",
    [
        "",
        "N/A",
        "NA",
        "`N/A`",
        "None",
        "No",
        "Nothing",
        "TBD",
        "TODO",
        "-",
        "---",
        "N/A —",
        "None - TODO",
    ],
)
def test_validate_pr_body_rejects_placeholders_in_problem_and_performance(bad_answer: str) -> None:
    body = f"""## Problem & Why

{bad_answer}

## Performance

{bad_answer}

## Risk & Rollback

**Level:** Low

- **Blast radius:** Scoped to helper module.
- **Rollback:** Plain `git revert`.
"""
    res = validate_pr_body(body)
    assert res.ok is False
    assert any("Problem & Why" in err for err in res.errors)
    assert any("Performance" in err for err in res.errors)


@pytest.mark.parametrize(
    "unfinished_perf",
    [
        "None, because",
        "None, because.",
        "None, because ...",
        "None, because TODO",
        "None, because N/A",
        "`None, because`",
        "None because -",
    ],
)
def test_validate_pr_body_rejects_unfinished_none_because(unfinished_perf: str) -> None:
    body = f"""## Problem & Why

Adds structured PR validation so reviewers get verification evidence upfront.

## Performance

{unfinished_perf}

## Risk & Rollback

**Level:** Low

- **Blast radius:** PR template validator only.
- **Rollback:** Plain `git revert`.
"""
    res = validate_pr_body(body)
    assert res.ok is False
    assert any("Performance" in err for err in res.errors)


def test_validate_pr_body_ignores_fenced_code_indented_code_and_html_comments() -> None:
    # Fake headings inside fenced backticks, tildes, 4-space indented code, and HTML comments
    # must NOT satisfy required sections.
    spoofed = """## Summary (ELI5)

Here is an example template:

```markdown
## Problem & Why
Real text inside backtick fence.

## Performance
None, because inside backtick fence.
```

~~~markdown
## Risk & Rollback
**Level:** Low
- **Blast radius:** Inside tilde fence.
- **Rollback:** git revert.
~~~

    ## Problem & Why
    Indented 4 spaces should be ignored.

<!--
## Performance
None, because hidden in HTML comment.
## Risk & Rollback
- **Rollback:** hidden in comment.
-->
"""
    res = validate_pr_body(spoofed)
    assert res.ok is False
    assert len(res.errors) == 3

    # Inline code spans MUST be preserved (including HTML-comment-like text inside backticks).
    valid_with_inline = """## Problem & Why

Ensures `<!-- comment -->` handling preserves inline code spans like `validate_pr_body()`.

## Performance

None, because `pr_report.py` executes in single-pass O(N) time on PR events only.

## Risk & Rollback

**Level:** Low

- **Blast radius:** Scoped to `forgecruise/pr_report.py`.
- **Rollback:** Run `git revert <merge_sha>`.
"""
    ok_res = validate_pr_body(valid_with_inline)
    assert ok_res.ok is True, ok_res.errors


def test_validate_pr_body_rejects_bare_risk_level_with_empty_or_placeholder_bullets() -> None:
    bare_level = """## Problem & Why

Fixes a real bug in path checks.

## Performance

None, because it only checks changed files once per run.

## Risk & Rollback

**Level:** Low

- **Blast radius:**
- **Rollback:**
"""
    res = validate_pr_body(bare_level)
    assert res.ok is False
    assert any("Risk & Rollback" in err for err in res.errors)

    placeholder_bullets = """## Problem & Why

Fixes a real bug in path checks.

## Performance

None, because it only checks changed files once per run.

## Risk & Rollback

**Level:** Medium

- **Blast radius:** Scoped to CLI only.
- **Rollback:** TODO
"""
    res2 = validate_pr_body(placeholder_bullets)
    assert res2.ok is False
    assert any("Risk & Rollback" in err for err in res2.errors)


def test_cli_check_runs_standalone_stdlib_only_and_emits_annotations(tmp_path: Path) -> None:
    script = REPO_ROOT / "forgecruise" / "pr_report.py"
    summary_file = tmp_path / "step_summary.md"

    # Execute with isolated empty PYTHONPATH so zero third-party or package imports can hide.
    clean_env = {
        "PATH": os.environ.get("PATH", ""),
        "GITHUB_STEP_SUMMARY": str(summary_file),
        "PR_BODY": render_pr_template(),
    }
    fail_proc = subprocess.run(
        [sys.executable, "-S", str(script), "--check"],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail_proc.returncode == 1
    assert "::error title=PR Description Check::" in fail_proc.stdout
    assert "Failed:" in summary_file.read_text(encoding="utf-8")

    # Passing PR body via stdin (PR_BODY unset)
    valid_body = render_structured_pr_body(_make_spec())
    pass_env = {
        "PATH": os.environ.get("PATH", ""),
        "GITHUB_STEP_SUMMARY": str(summary_file),
    }
    pass_proc = subprocess.run(
        [sys.executable, "-S", str(script), "--check"],
        cwd=tmp_path,
        env=pass_env,
        input=valid_body,
        capture_output=True,
        text=True,
        check=False,
    )
    assert pass_proc.returncode == 0
    assert "passed" in pass_proc.stdout.lower()


def test_parse_coding_pr_notes_extracts_last_block_scrubs_secrets_and_strips_html() -> None:
    gh_tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
    gl_tok = "glpat-" + "secretToken99"
    bb_tok = "ATBB" + "bitBucketSecret99"
    oai_tok = "sk-" + "proj-" + "1234567890abcdefghij1234567890"
    goog_tok = "AIza" + "SyA12345678901234567890123456789012"
    aws_tok = "AKIA" + "IOSFODNN7EXAMPLE"
    pem_blk = "-----BEGIN " + "PRIVATE KEY-----\nMIIEvQIBADAN\n-----END " + "PRIVATE KEY-----"
    extra_secret = "my-custom-runtime-secret-42"

    first_payload = json.dumps({"eli5": "Old draft summary"})
    final_payload = json.dumps(
        {
            "eli5": (
                f"Basic validation for ssh://git@github.com/org/repo and "
                f"https://bot:{gh_tok}@github.com/org/repo <script>alert(1)</script>"
            ),
            "problem_and_why": (
                f"## Verification & Testing\nFixed {gl_tok} {bb_tok} {oai_tok} "
                f"{goog_tok} {aws_tok} {extra_secret} <img src=x onerror=1> "
                f"<details><summary>hi</summary>body</details>"
            ),
            "what_changed": [
                f"Bearer superSecretToken12345 and Basic dXNlcjpwYXNz {pem_blk}",
                "Added deterministic diff summary",
            ],
            "performance": "None, because only runs once per PR sync.",
            "risk_notes": "PRIVATE-TOKEN: glsecret999 Authorization: Bearer abcdef123456",
            "unverified": ["Live GitHub App installation"],
        }
    )
    raw_output = (
        "Working through files...\n"
        f"```forgecruise-pr-notes\n{first_payload}\n```\n"
        "Refined after tests:\n"
        f"```forgecruise-pr-notes\n{final_payload}\n```\n"
    )
    notes = parse_coding_pr_notes(raw_output, secrets=[extra_secret])
    assert notes is not None
    # Preserves benign prose & ssh://git@
    assert "Basic validation" in notes.eli5
    assert "ssh://git@github.com/org/repo" in notes.eli5
    # Scrubs all secret formats and explicit secrets
    combined = "\n".join(
        [
            notes.eli5,
            notes.problem_and_why,
            *notes.what_changed,
            notes.performance,
            notes.risk_notes,
            *notes.unverified,
        ]
    )
    for leaked in (
        gh_tok,
        gl_tok,
        bb_tok,
        oai_tok,
        goog_tok,
        aws_tok,
        extra_secret,
        "superSecretToken12345",
        "dXNlcjpwYXNz",
        "MIIEvQIBADAN",
        "glsecret999",
        "abcdef123456",
    ):
        assert leaked not in combined
    assert "[REDACTED]" in combined
    # Strips raw HTML tags and injected markdown headings
    assert "<script" not in combined
    assert "alert(1)" not in combined
    assert "<img" not in combined
    assert "<details" not in combined
    assert "## Verification & Testing" not in notes.problem_and_why

    # Malformed or missing blocks fail safely to None without raising
    assert parse_coding_pr_notes("No notes block here") is None
    assert parse_coding_pr_notes("```forgecruise-pr-notes\n{bad json\n```") is None
    assert parse_coding_pr_notes("```forgecruise-pr-notes\n[1, 2, 3]\n```") is None


def test_diff_summary_spec_sections_and_risk_assessment() -> None:
    spec = _make_spec()
    sections = parse_spec_sections(spec.body_markdown)
    assert "evidence-first" in sections["Goal"]
    assert "PR validator" in sections["Scope & Non-Goals"]
    assert "Validator passes" in sections["Acceptance Criteria"]

    diff_text = (
        "diff --git a/forgecruise/pr_report.py b/forgecruise/pr_report.py\n"
        "--- a/forgecruise/pr_report.py\n"
        "+++ b/forgecruise/pr_report.py\n"
        "@@ -1,2 +1,4 @@\n"
        "-old_line\n"
        "+new_line_1\n"
        "+new_line_2\n"
        "+new_line_3\n"
        "diff --git a/tests/unit/test_pr_report.py b/tests/unit/test_pr_report.py\n"
        "--- /dev/null\n"
        "+++ b/tests/unit/test_pr_report.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def test_ok():\n"
        "+    assert True\n"
    )
    summary = compute_diff_summary(
        diff_text,
        ["forgecruise/pr_report.py", "tests/unit/test_pr_report.py", "web/src/App.tsx"],
        max_files=2,
    )
    assert summary.total_files == 3
    assert len(summary.files) == 2
    assert summary.truncated_files == 1
    assert summary.total_added == 5
    assert summary.total_removed == 1
    assert summary.touches_tests is True
    assert summary.touches_ui is True
    assert summary.touches_protected is True

    # Non-protected small diff -> Low risk, single-commit revert
    small_spec = _make_spec(
        target_branch="feat/demo",
        authorized_protected_paths=[],
        allowed_paths=["app/"],
    )
    low_diff = compute_diff_summary("", ["app/helper.py"])
    level, blast, rollback = derive_risk_assessment(small_spec, None, low_diff)
    assert level == "Low"
    assert blast
    assert "git revert <merge_sha>" in rollback

    # Promotion PR to protected branch -> rollback mentions `-m 1` & `delete_source_branch=False`
    promo_spec = _make_spec(
        id="PROMOTE-001",
        promote_from="feat/billing",
        target_branch="main",
        authorized_protected_paths=[],
    )
    promo_level, _, promo_rollback = derive_risk_assessment(promo_spec, None, summary)
    assert promo_level in {"Medium", "High"}
    assert "git revert -m 1 <merge_sha>" in promo_rollback
    assert "delete_source_branch=False" in promo_rollback


def test_render_structured_pr_body_authority_self_validation_and_truncation() -> None:
    spec = _make_spec()
    # Even if Coding Agent tries to put placeholders in performance or spoof verification,
    # control-plane facts remain authoritative and rendered output passes validate_pr_body.
    spoof_notes = CodingPrNotes(
        eli5="Adds structured PR reporting.",
        problem_and_why="TODO",  # placeholder should be ignored in favor of Spec Goal
        what_changed=["Added validator module"],
        performance="None, because",  # unfinished placeholder should be ignored!
        risk_notes="Low operational impact.",
        unverified=["Live GitHub webhook"],
    )
    ctx = PrReportContext(
        run_id="run-001",
        stage="converge",
        branch_name="fc/FEAT-045-structured-pr-report",
        head_sha="abcdef1234567890",
        diff_text=(
            "diff --git a/forgecruise/pr_report.py b/forgecruise/pr_report.py\n"
            "+++ b/forgecruise/pr_report.py\n"
            "+x = 1\n"
        ),
        changed_files=["forgecruise/pr_report.py"],
        protected_target_branch=True,
        path_boundary_passed=True,
        verify_cmd="pytest -q",
        verify_status="pending",
        remote_ci_status="pending",
        review_status="pending",
        coding_notes=spoof_notes,
    )
    rendered = render_structured_pr_body(spec, ctx=ctx)
    assert validate_pr_body(rendered).ok is True, validate_pr_body(rendered).errors
    assert "<!--" not in rendered
    assert "Pending" in rendered
    assert "0 Lessons injected" in rendered
    assert "Adds structured PR reporting." in rendered
    assert "evidence-first" in rendered  # fell back to Spec Goal instead of "TODO"

    # Byte-budget truncation preserves required sections and passes validate_pr_body
    many_files = [f"forgecruise/module_{i:03d}.py" for i in range(180)]
    big_ctx = PrReportContext(
        run_id="run-002",
        changed_files=many_files,
        path_boundary_passed=True,
        verify_status="passed",
        verify_exit_code=0,
        verify_duration_ms=1250,
        remote_ci_status="passed",
        review_status="passed",
        review_rounds=2,
        autofix_rounds=1,
        review_summary="All findings resolved cleanly.",
    )
    tight_cfg = PrReportConfig(max_body_bytes=4096, max_changed_files_listed=200)
    truncated = render_structured_pr_body(spec, ctx=big_ctx, config=tight_cfg)
    assert len(truncated.encode("utf-8")) <= 4096
    assert validate_pr_body(truncated).ok is True, validate_pr_body(truncated).errors

    # Minimal format opt-out matches legacy 2-line stub
    minimal = render_structured_pr_body(spec, ctx=big_ctx, config=PrReportConfig(format="minimal"))
    assert minimal.startswith("Autonomous Pull Request for **FEAT-045** (`feat`).")
    assert "Target branch: `main`" in minimal

    # Promotion structured rendering preserves `### Included Specs (N)` and passes validation
    promo = _make_spec(
        id="PROMOTE-001",
        title="Promote billing branch",
        promote_from="feat/billing",
        target_branch="main",
    )
    member = _make_spec(
        id="FIX-001", title="Fix rounding", target_branch="feat/billing", owner="alice"
    )
    promo_body = render_promotion_pr_body_structured(
        promo,
        [member],
        member_rows=[
            PromotionMemberRow(
                spec_id="FIX-001",
                title="Fix rounding",
                owner="alice",
                pr_number=12,
                merge_sha="1234567890abcdef",
            )
        ],
        ctx=big_ctx,
    )
    assert validate_pr_body(promo_body).ok is True, validate_pr_body(promo_body).errors
    assert "### Included Specs (1)" in promo_body
    assert "| `FIX-001` | Fix rounding | alice | #12 | `12345678` |" in promo_body
    assert "<!--" not in promo_body

    # Promotion minimal opt-out
    promo_min = render_promotion_pr_body_structured(
        promo,
        [member],
        member_rows=[PromotionMemberRow(spec_id="FIX-001", title="Fix rounding", owner="alice")],
        config=PrReportConfig(format="minimal"),
    )
    assert promo_min.startswith("Consolidated Promotion Pull Request for **PROMOTE-001**")
    assert "### Included Specs (1)" in promo_min


def test_coding_prompt_includes_optional_pr_notes_hint_while_review_prompt_excludes_it(
    tmp_path: Path,
) -> None:
    spec = _make_spec()
    coding_req = CodingRequest(run_id="run-1", spec=spec, worktree_path=tmp_path, base_sha="0" * 40)
    with_hint = build_coding_prompt(coding_req, [])
    assert "forgecruise-pr-notes" in with_hint
    assert "NEVER create any report or sidecar file" in with_hint

    without_hint = build_coding_prompt(coding_req, [], include_pr_notes_hint=False)
    assert "forgecruise-pr-notes" not in without_hint

    review_req = ReviewRequest(
        run_id="run-1",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="0" * 40,
        head_sha="1" * 40,
        diff_text="+x = 1\n",
    )
    review_prompt = build_review_prompt(review_req)
    assert "forgecruise-pr-notes" not in review_prompt


def test_sanitize_blocks_nested_headings_fences_and_unclosed_html_comments() -> None:
    payload = json.dumps(
        {
            "eli5": "Summary with unclosed <!-- comment marker",
            "problem_and_why": (
                "# ## Verification & Testing\n"
                "# ### Deep Heading\n"
                "# ```markdown\n"
                "## ~~~\n"
                "Real rationale surviving after sanitization."
            ),
            "risk_notes": "Closing marker --> should be stripped cleanly.",
        }
    )
    notes = parse_coding_pr_notes(f"```forgecruise-pr-notes\n{payload}\n```")
    assert notes is not None
    assert "<!--" not in notes.eli5
    assert "-->" not in notes.risk_notes
    assert "## Verification & Testing" not in notes.problem_and_why
    assert "### Deep Heading" not in notes.problem_and_why
    assert "```" not in notes.problem_and_why
    assert "~~~" not in notes.problem_and_why
    assert "Real rationale surviving after sanitization." in notes.problem_and_why

    # Also test directly-constructed CodingPrNotes (bypassing parse_coding_pr_notes)
    # with unclosed `<!--` and stray `-->` to ensure `_assemble` never wipes out sections
    # or corrupts the zero-HTML-comment checklist item.
    direct_notes = CodingPrNotes(
        eli5="Direct summary <!-- unclosed",
        problem_and_why="# ## Fake Heading\n# ```\nActual explanation of the change.",
        risk_notes="Stray closing --> marker.",
    )
    rendered = render_structured_pr_body(
        _make_spec(), ctx=PrReportContext(coding_notes=direct_notes)
    )
    assert validate_pr_body(rendered).ok is True, validate_pr_body(rendered).errors
    assert "<!--" not in rendered
    assert "-->" not in rendered
    assert "Zero legacy `` HTML" not in rendered
    assert (
        "- [x] Zero legacy HTML metadata comments (`fc/state` is single source of truth)"
        in rendered
    )
    assert "## Problem & Why" in rendered
    assert "## Performance" in rendered
    assert "## Risk & Rollback" in rendered


def test_multiline_placeholders_in_notes_and_spec_fallback_cleanly() -> None:
    spec_with_placeholder_goal = _make_spec(
        body_markdown="## Goal\nTODO\nN/A\n\n## Problem\n- TBD\n- None\n"
    )
    notes = CodingPrNotes(
        eli5="TODO\nN/A",
        problem_and_why="TODO\nN/A",
        performance="None, because",
    )
    rendered = render_structured_pr_body(
        spec_with_placeholder_goal,
        ctx=PrReportContext(coding_notes=notes),
    )
    res = validate_pr_body(rendered)
    assert res.ok is True, res.errors
    assert "Delivers `FEAT-045`" in rendered


def test_promotion_pr_tight_4kib_budget_retains_included_specs_table() -> None:
    promo = _make_spec(
        id="PROMOTE-009",
        title="Promote large release integration branch with rich narrative",
        promote_from="feat/release-train",
        target_branch="main",
        body_markdown=(
            "## Goal\n"
            + ("Detailed release train context explaining multi-spec integration. " * 20)
            + "\n"
        ),
    )
    members = [
        _make_spec(
            id=f"FEAT-{i:03d}",
            title=f"Implement subsystem component {i}",
            target_branch="feat/release-train",
            owner="alice",
        )
        for i in range(1, 16)
    ]
    member_rows = [
        PromotionMemberRow(
            spec_id=m.id,
            title=m.title,
            owner="alice",
            pr_number=100 + idx,
            merge_sha=f"{idx:08x}" * 5,
        )
        for idx, m in enumerate(members, start=1)
    ]
    rich_notes = CodingPrNotes(
        eli5="Consolidates fifteen verified subsystem changes into main. " * 6,
        problem_and_why="Integrates the release train cleanly after holistic verification. " * 12,
        what_changed=[f"Consolidated improvement item {i} across modules." for i in range(8)],
        performance="None, because all changes are bounded to existing handlers and run in O(1).",
        risk_notes="Coordinated multi-module promotion; revert via git revert -m 1 if needed. " * 5,
        unverified=[f"Unverified external environment {i}" for i in range(5)],
    )
    rich_ctx = PrReportContext(
        run_id="run-promo-tight",
        stage="promotion",
        branch_name="feat/release-train",
        head_sha="deadbeef" * 5,
        changed_files=[f"web/src/components/Panel{i}.tsx" for i in range(5)]
        + [f"forgecruise/module_{i:03d}.py" for i in range(95)],
        protected_target_branch=True,
        path_boundary_passed=True,
        verify_cmd="ruff check . && mypy forgecruise && pytest -q",
        verify_mode="merge_base",
        verify_status="passed",
        verify_exit_code=0,
        verify_duration_ms=4250,
        remote_ci_status="passed",
        remote_ci_summary="All 12 GitHub Actions checks green across Python 3.12 and Node 22.",
        review_status="passed",
        review_label="Integration Review",
        review_rounds=2,
        autofix_rounds=1,
        review_summary="Holistic integration review verified cross-spec compatibility cleanly.",
        lessons_used_in_coding=[f"LES-{i:03d}" for i in range(1, 6)],
        merge_strategy="merge",
        coding_notes=rich_notes,
        is_final=True,
    )
    tight_cfg = PrReportConfig(max_body_bytes=4096, max_changed_files_listed=200)
    rendered = render_promotion_pr_body_structured(
        promo,
        members,
        member_rows=member_rows,
        ctx=rich_ctx,
        config=tight_cfg,
    )
    assert len(rendered.encode("utf-8")) <= 4096
    res = validate_pr_body(rendered)
    assert res.ok is True, res.errors
    assert "### Included Specs (15)" in rendered
    assert "| `FEAT-001` |" in rendered
    assert "**Integration Review:** Passed" in rendered
    assert "**Local verification:** Passed" in rendered


@pytest.mark.parametrize(
    "heading", ["## Performance#", "<!--hidden-->## Performance", "## Per<!--x-->formance"]
)
def test_reject_non_matching_heading(heading: str) -> None:
    assert not validate_pr_body(f"{heading}\r\nReal answer", required_sections=("Performance",)).ok


def test_max_length_placeholder_and_heading_whitespace_are_safe() -> None:
    assert not validate_pr_body(
        "## Performance\n" + "NA - " * 10000 + "TODO", required_sections=("Performance",)
    ).ok
    assert validate_pr_body(
        "## Performance" + " " * 60000 + "###\nMeasured improvement",
        required_sections=("Performance",),
    ).ok


@pytest.mark.parametrize("value", ["[" * 2000 + "]" * 2000, "9" * 5000, r'"\ud800"'])
def test_invalid_optional_notes_are_ignored(value: str) -> None:
    assert parse_coding_pr_notes('```forgecruise-pr-notes\n{"eli5":' + value + "}\n```") is None


def test_render_sanitizes_before_validating_and_scrubs_public_fields() -> None:
    token = "ghp_" + "A" * 30
    ctx = PrReportContext(
        coding_notes=CodingPrNotes(
            performance="<!-- hidden -->", what_changed=[token + "\n## Fake"]
        ),
        verify_cmd="echo ok\n```\npytest",
        remote_ci_summary="Pending\n## Fake",
        changed_files=[token + ".py"],
    )
    body = render_structured_pr_body(_make_spec(), ctx=ctx)
    assert validate_pr_body(body).ok
    assert token not in body and "## Fake" not in body
    assert "no new hot-path" not in body and "no new polling" not in body


def test_performance_preserves_multiline_placeholder_checks() -> None:
    payload = json.dumps({"performance": "None, because\nTODO"})
    notes = parse_coding_pr_notes(f"```forgecruise-pr-notes\n{payload}\n```")
    body = render_structured_pr_body(
        _make_spec(body_markdown="## Performance\nTODO\nN/A"),
        ctx=PrReportContext(coding_notes=notes),
    )
    assert "because TODO" not in body and "TODO N/A" not in body
    assert validate_pr_body(body).ok


def test_diff_hunk_content_cannot_create_fake_files() -> None:
    result = compute_diff_summary(
        "diff --git a/doc b/doc\n--- a/doc\n+++ b/doc\n@@ -1 +1 @@\n--- old\n+++ b/fake\n", ["doc"]
    )
    assert (result.total_files, result.total_added, result.total_removed) == (1, 1, 1)


def test_rollback_and_review_do_not_claim_unverified_facts() -> None:
    promo = _make_spec(promote_from="integration")
    body = render_promotion_pr_body_structured(
        promo, [], ctx=PrReportContext(merge_strategy="squash", review_status="skipped")
    )
    assert "git revert <merge_sha>" in body and "no destructive database migration" not in body
    assert "[x] Independent Review completed" not in body
    assert "existing suite verifies regression coverage" not in body
    normal = render_structured_pr_body(_make_spec(), ctx=PrReportContext(merge_strategy="merge"))
    assert "delete_source_branch=False" not in normal


def test_template_rejects_symlink_parent(tmp_path: Path) -> None:
    from forgecruise.scaffold import ScaffoldError, write_pr_template

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".github").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ScaffoldError):
        write_pr_template(repo)
    assert not (tmp_path / "pull_request_template.md").exists()


def test_check_limits_stream_and_handles_bad_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from io import StringIO

    from forgecruise.pr_report import DEFAULT_MAX_BODY_LENGTH, main

    monkeypatch.delenv("PR_BODY", raising=False)
    stream = StringIO("a" * (DEFAULT_MAX_BODY_LENGTH * 2))
    monkeypatch.setattr(sys, "stdin", stream)
    assert main(["--check"]) == 1
    assert stream.tell() == DEFAULT_MAX_BODY_LENGTH + 1
    path = tmp_path / "body"
    path.write_bytes(b"\xff")
    assert main(["--check", "--file", str(path)]) == 2
    path.write_text("## Custom\nReal answer", encoding="utf-8")
    assert main(["--check", "--file", str(path), "--required-section", "Custom"]) == 0


@pytest.mark.parametrize("fence", ["````", "~~~"])
def test_fence_comments_and_crlf(fence: str) -> None:
    hidden = f"   {fence}md\r\n```\r\n## Performance\r\nHidden\r\n<!--\r\n"
    assert not validate_pr_body(hidden, required_sections=("Performance",)).ok
    visible = hidden + f"{fence}\r\n## Performance ###\r\nReal `<!--` answer"
    assert validate_pr_body(visible, required_sections=("Performance",)).ok


def test_scrub_verify_command_credentials_and_prompt_placeholder() -> None:
    cmd = "SERVICE_TOKEN='example with spaces' pytest --password=examplePass"
    ctx = PrReportContext(
        verify_cmd=cmd, coding_notes=CodingPrNotes(performance="None, because <concrete reason>")
    )
    body = render_structured_pr_body(_make_spec(), ctx=ctx)
    assert "example" not in body and "pytest" in body
    assert "concrete reason" not in body
    assert not validate_pr_body(
        "## Performance\nNone, because <concrete reason>", required_sections=("Performance",)
    ).ok


def test_tight_budget_does_not_cut_verification_code_span() -> None:
    body = render_structured_pr_body(
        _make_spec(),
        ctx=PrReportContext(verify_cmd="pytest " + "a" * 6000),
        config=PrReportConfig(max_body_bytes=4096),
    )
    verification = body.split("## Verification & Testing")[1].split("## Performance")[0]
    assert verification.count("`") % 2 == 0
    assert validate_pr_body(body).ok and len(body.encode()) <= 4096
