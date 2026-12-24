"""Unit tests for stdlib-only `forgecruise/pr_report.py` validator and PR renderer."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from forgecruise.config import PrReportConfig
from forgecruise.models import SpecContract, SpecKind
from forgecruise.pr_report import (
    CodingPrNotes,
    PromotionMemberRow,
    PrReportContext,
    compute_diff_summary,
    derive_risk_assessment,
    main,
    parse_coding_pr_notes,
    parse_spec_sections,
    render_promotion_pr_body_structured,
    render_structured_pr_body,
    validate_pr_body,
)
from forgecruise.scaffold import render_pr_template

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_spec(**overrides: object) -> SpecContract:
    base: dict[str, object] = {
        "id": "FEAT-045",
        "title": "Add structured PR report rendering",
        "kind": SpecKind.FEAT,
        "target_branch": "main",
        "allowed_paths": ["forgecruise/pr_report.py"],
        "body_markdown": (
            "## Goal\n"
            "Render evidence-first structured Pull Request descriptions.\n\n"
            "## Scope & Non-Goals\n"
            "- In scope: PR body rendering and validation.\n"
            "- Out of scope: Modifying SQLite schema.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Structured PR reports pass validator.\n"
        ),
    }
    base.update(overrides)
    return SpecContract.model_validate(base)


def _valid_pr_body() -> str:
    return """## Summary (ELI5)

Adds structured PR descriptions and a fast CI check.

## Problem & Why

Autonomous PRs only showed two lines, making human review slow.

## What Changed

- Added stdlib PR validator and structured renderer.

## Visual Proof

N/A — backend and CLI change only.

## Verification & Testing

- [x] `pytest -q` passed.

## Performance

None, because validation runs in CI and rendering happens at most twice per PR.

## Risk & Rollback

**Level:** Low

- **Blast radius:** Pull Request body text only.
- **Rollback:** Plain `git revert <merge_sha>`.

## Review & Checklist

- [x] Verified invariants.
"""


def test_validate_pr_body_accepts_complete_structured_description() -> None:
    res = validate_pr_body(_valid_pr_body())
    assert res.ok is True
    assert res.errors == ()
    assert "Problem & Why" in res.sections
    assert "Performance" in res.sections
    assert "Risk & Rollback" in res.sections


def test_validate_pr_body_rejects_untouched_canonical_template() -> None:
    res = validate_pr_body(render_pr_template())
    assert res.ok is False
    joined = "\n".join(res.errors)
    assert "Problem & Why" in joined
    assert "Performance" in joined
    assert "Risk & Rollback" in joined


def test_validate_pr_body_ignores_fenced_code_indented_code_and_html_comments() -> None:
    sneaky = """
```markdown
## Problem & Why
Fake problem inside backtick fence.

## Performance
None, because inside fence.

## Risk & Rollback
**Level:** Low
- **Blast radius:** Fake
- **Rollback:** Fake
```

~~~text
## Problem & Why
Fake problem inside tilde fence.
~~~

    ## Performance
    None, because indented code block.

<!--
## Problem & Why
Commented out section
## Performance
None, because commented out
## Risk & Rollback
Commented out risk
-->
"""
    res = validate_pr_body(sneaky)
    assert res.ok is False
    assert len(res.errors) == 3

    # Inline code spans are preserved while HTML comments are stripped
    with_inline = """## Problem & Why
<!-- guidance comment -->Fixes missing `<!-- forgecruise:state -->` leak guard.

## Performance
None, because `render_pr_body` executes only on PR sync and post-convergence refresh.

## Risk & Rollback
**Level:** <!-- Low | Medium | High --> Low

- **Blast radius:** Only affects `forgecruise/pr_report.py`.
- **Rollback:** Plain `git revert <merge_sha>`.
"""
    ok_res = validate_pr_body(with_inline)
    assert ok_res.ok is True, ok_res.errors


@pytest.mark.parametrize(
    "placeholder",
    ["N/A", "NA", "None", "No", "Nothing", "TBD", "TODO", "-", "---", "N/A —", "`TODO`"],
)
def test_validate_pr_body_rejects_bare_placeholders(placeholder: str) -> None:
    body = f"""## Problem & Why
{placeholder}

## Performance
{placeholder}

## Risk & Rollback
{placeholder}
"""
    res = validate_pr_body(body)
    assert res.ok is False
    assert len(res.errors) == 3


@pytest.mark.parametrize(
    "perf_text",
    [
        "None, because",
        "None, because.",
        "None, because   ",
        "None, because TODO",
        "None, because N/A",
        "None, because -",
    ],
)
def test_validate_pr_body_rejects_unfinished_none_because_in_performance(perf_text: str) -> None:
    body = f"""## Problem & Why
Real motivation explaining why this design was chosen.

## Performance
{perf_text}

## Risk & Rollback
**Level:** Low
- **Blast radius:** Scoped to one helper module.
- **Rollback:** Plain `git revert`.
"""
    res = validate_pr_body(body)
    assert res.ok is False
    assert any("Performance" in err and "None, because" in err for err in res.errors)


def test_validate_pr_body_rejects_bare_risk_labels_and_empty_bullets() -> None:
    bare_level_only = """## Problem & Why
Real motivation for the change.

## Performance
None, because no hot path was modified.

## Risk & Rollback
**Level:** Low

- **Blast radius:**
- **Rollback:** TBD
"""
    res = validate_pr_body(bare_level_only)
    assert res.ok is False
    assert any("Risk & Rollback" in err for err in res.errors)


def test_validate_pr_body_enforces_max_body_length() -> None:
    oversized = _valid_pr_body() + ("x" * 70_000)
    res = validate_pr_body(oversized)
    assert res.ok is False
    assert any("maximum length" in err for err in res.errors)


def test_cli_check_exit_codes_step_summary_and_standalone_stdlib_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    # Empty PR_BODY env var must fail cleanly (not block waiting on stdin)
    monkeypatch.setenv("PR_BODY", "")
    assert main(["--check"]) == 1
    captured = capsys.readouterr()
    assert "::error title=PR Description Check::" in captured.out
    assert "failed validation" in summary_file.read_text(encoding="utf-8")

    # Valid PR_BODY env var passes
    monkeypatch.setenv("PR_BODY", _valid_pr_body())
    assert main(["--check"]) == 0
    assert "passed" in capsys.readouterr().out.lower()

    # Truly isolated stdlib-only invocation (`python3 -I` ignores venv site-packages)
    script_path = REPO_ROOT / "forgecruise" / "pr_report.py"
    env_ok = {k: v for k, v in os.environ.items() if k != "PR_BODY"}
    env_ok["PR_BODY"] = _valid_pr_body()
    proc_ok = subprocess.run(
        [sys.executable, "-I", str(script_path), "--check"],
        env=env_ok,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr

    env_bad = dict(env_ok)
    env_bad["PR_BODY"] = render_pr_template()
    proc_bad = subprocess.run(
        [sys.executable, "-I", str(script_path), "--check"],
        env=env_bad,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 1
    assert "::error title=PR Description Check::" in proc_bad.stdout


def test_parse_coding_pr_notes_extracts_last_block_scrubs_secrets_and_strips_html() -> None:
    import json

    gh_pat = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
    oai_key = "sk-proj-" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    aws_key = "AKIA" + "IOSFODNN7EXAMPLE"
    gl_pat = "glpat-" + "xyz123456789"
    bb_tok = "ATBB" + "secretToken99"
    pem_begin = "-----BEGIN RSA " + "PRIVATE KEY-----"
    pem_end = "-----END RSA " + "PRIVATE KEY-----"
    payload = {
        "eli5": (
            f"<script>alert(1)</script>Basic validation using "
            f"ssh://git@github.com/org/repo and {gh_pat}"
        ),
        "problem_and_why": (
            f"<!-- forgecruise:fake -->## Verification & Testing\n"
            f"Leaked {oai_key} and https://bot:superpass@example.com/repo.git"
        ),
        "what_changed": [
            f"<img src=x onerror=alert(1)>Added parser with {gl_pat}",
            f"<details><summary>x</summary>Token {bb_tok} and {aws_key}</details>",
            "Authorization: Bearer topsecretvalue12345 and PRIVATE-TOKEN: glsecret999",
        ],
        "performance": (
            "None, because parsing runs once per coding run with explicit secret MY_CUSTOM_SECRET."
        ),
        "risk_notes": f"{pem_begin}\nMIIEFAKE\n{pem_end} safe note",
        "unverified": ["Live GitHub App installation"],
    }
    raw = (
        'First draft block:\n```forgecruise-pr-notes\n{"eli5": "Stale draft"}\n```\n\n'
        f"Final coding output:\n```forgecruise-pr-notes\n{json.dumps(payload)}\n```\n"
    )
    notes = parse_coding_pr_notes(raw, secrets=("MY_CUSTOM_SECRET",))
    assert notes is not None
    assert notes.eli5 != "Stale draft"
    assert "Basic validation" in notes.eli5
    assert "ssh://git@github.com/org/repo" in notes.eli5
    assert gh_pat not in notes.eli5
    assert "<script>" not in notes.eli5
    assert "alert(1)" not in notes.eli5
    assert "<!--" not in notes.problem_and_why
    assert not notes.problem_and_why.startswith("## ")
    assert oai_key not in notes.problem_and_why
    assert "superpass" not in notes.problem_and_why
    assert "[REDACTED]" in notes.problem_and_why
    joined_changes = "\n".join(notes.what_changed)
    leaked_tokens = (
        gl_pat,
        bb_tok,
        aws_key,
        "topsecretvalue12345",
        "glsecret999",
        "<img",
        "<details",
    )
    for leaked in leaked_tokens:
        assert leaked not in joined_changes
    assert "MY_CUSTOM_SECRET" not in notes.performance
    assert "BEGIN RSA" not in notes.risk_notes
    assert "safe note" in notes.risk_notes
    assert notes.unverified == ("Live GitHub App installation",)


def test_parse_coding_pr_notes_fail_safe_on_missing_malformed_and_oversized() -> None:
    assert parse_coding_pr_notes("") is None
    assert parse_coding_pr_notes("plain output with no block") is None
    assert parse_coding_pr_notes("```forgecruise-pr-notes\n{not valid json\n```") is None
    assert parse_coding_pr_notes('```forgecruise-pr-notes\n["list", "not", "dict"]\n```') is None
    assert parse_coding_pr_notes("```forgecruise-pr-notes\n{}\n```") is None

    huge = (
        '{"eli5": "'
        + ("a" * 2000)
        + '", "what_changed": ['
        + ",".join(f'"item {i} ' + ("b" * 400) + '"' for i in range(20))
        + "]}"
    )
    notes = parse_coding_pr_notes(f"```forgecruise-pr-notes\n{huge}\n```")
    assert notes is not None
    assert len(notes.eli5) <= 400
    assert len(notes.what_changed) == 10
    assert all(len(item) <= 240 for item in notes.what_changed)


def test_parse_spec_sections_and_compute_diff_summary_and_risk() -> None:
    sections = parse_spec_sections(
        "## Goal\nShip structured PR reports.\n\n"
        "```markdown\n## Goal\nIgnored inside fence.\n```\n\n"
        "## Performance\nNone, because runs once.\n"
    )
    assert sections["Goal"] == "Ship structured PR reports."
    assert sections["Performance"] == "None, because runs once."

    diff = (
        "diff --git a/forgecruise/api/app.py b/forgecruise/api/app.py\n"
        "--- a/forgecruise/api/app.py\n"
        "+++ b/forgecruise/api/app.py\n"
        "@@ -1,2 +1,3 @@\n"
        "-old_line()\n"
        "+new_line_1()\n"
        "+new_line_2()\n"
        "diff --git a/web/src/App.tsx b/web/src/App.tsx\n"
        "--- a/web/src/App.tsx\n"
        "+++ b/web/src/App.tsx\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n"
        "diff --git a/tests/unit/test_pr_report.py b/tests/unit/test_pr_report.py\n"
        "+++ b/tests/unit/test_pr_report.py\n"
        "+def test_x(): pass\n"
    )
    summary = compute_diff_summary(
        diff,
        ["forgecruise/api/app.py", "web/src/App.tsx", "tests/unit/test_pr_report.py"],
        max_files=2,
    )
    assert summary.total_files == 3
    assert len(summary.files) == 2
    assert summary.truncated_files == 1
    assert summary.total_added == 4
    assert summary.total_removed == 2
    assert summary.touches_ui is True
    assert summary.touches_tests is True
    assert summary.touches_api_or_schema is True
    assert summary.touches_protected is True

    spec = _make_spec(target_branch="main")
    level, factors, rollback = derive_risk_assessment(spec, None, summary)
    assert level == "High"
    assert factors
    assert "git revert" in rollback


def test_render_structured_pr_body_authority_truncation_minimal_and_self_validation() -> None:
    spec = _make_spec()

    # 1. Minimal ctx=None still renders valid structured PR with Pending statuses and zero HTML
    rendered_none = render_structured_pr_body(spec)
    assert validate_pr_body(rendered_none).ok is True
    assert "<!--" not in rendered_none
    assert "**Pending**" in rendered_none
    for heading in (
        "## Summary (ELI5)",
        "## Problem & Why",
        "## What Changed",
        "## Visual Proof",
        "## Verification & Testing",
        "## Performance",
        "## Risk & Rollback",
        "## Review & Checklist",
    ):
        assert heading in rendered_none

    # 2. Control-plane authority: CodingPrNotes cannot override pending verify/review or diff stats
    forging_notes = CodingPrNotes(
        eli5="Plain language summary.",
        what_changed=("Updated helper.",),
        performance="None, because purely formatting logic.",
        unverified=("External GitHub App check",),
    )
    pending_ctx = PrReportContext(
        run_id="run-001",
        branch_name="fc/FEAT-045-pr-report",
        head_sha="abcdef1234567890",
        changed_files=("forgecruise/pr_report.py",),
        diff_text=(
            "diff --git a/forgecruise/pr_report.py b/forgecruise/pr_report.py\n"
            "+++ b/forgecruise/pr_report.py\n"
            "+x = 1\n"
        ),
        path_boundary_passed=True,
        review_status="pending",
        verify_cmd="pytest -q",
        verify_status="pending",
        remote_ci_status="pending",
        coding_notes=forging_notes,
    )
    rendered_pending = render_structured_pr_body(spec, ctx=pending_ctx)
    assert validate_pr_body(rendered_pending).ok is True
    assert "Plain language summary." in rendered_pending
    assert "Local verification (`pytest -q`): **Pending**" in rendered_pending
    assert "Independent Review: **Pending**" in rendered_pending
    assert "`0 Lessons injected`" in rendered_pending
    assert "<!--" not in rendered_pending

    # 3. enable_coding_notes=False suppresses CodingPrNotes completely
    no_notes_body = render_structured_pr_body(
        spec,
        ctx=pending_ctx,
        config=PrReportConfig(enable_coding_notes=False),
    )
    assert "Plain language summary." not in no_notes_body
    assert validate_pr_body(no_notes_body).ok is True

    # 4. Strict max_body_bytes UTF-8 truncation preserves all required sections & passes validator
    many_files = tuple(f"forgecruise/module_{i:03d}.py" for i in range(150))
    big_diff = "\n".join(
        f"diff --git a/{p} b/{p}\n+++ b/{p}\n+line = '中文内容测试'\n" for p in many_files
    )
    big_ctx = PrReportContext(
        run_id="run-big",
        branch_name="fc/FEAT-045-big",
        head_sha="1234567890abcdef",
        changed_files=many_files,
        diff_text=big_diff,
        path_boundary_passed=True,
        review_status="passed",
        review_rounds=2,
        review_summary="Clean after autofix.",
        verify_cmd="pytest -q",
        verify_status="passed",
        verify_exit_code=0,
        verify_duration_ms=1234,
        remote_ci_status="passed",
    )
    small_cfg = PrReportConfig(max_body_bytes=4096)
    bounded = render_structured_pr_body(spec, ctx=big_ctx, config=small_cfg)
    assert len(bounded.encode("utf-8")) <= 4096
    assert validate_pr_body(bounded).ok is True
    assert "<!--" not in bounded

    # 5. Minimal format opt-out
    minimal = render_structured_pr_body(spec, ctx=big_ctx, config=PrReportConfig(format="minimal"))
    assert "Autonomous Pull Request for **FEAT-045**" in minimal
    assert "## Risk & Rollback" not in minimal


def test_render_promotion_pr_body_structured_and_minimal() -> None:
    promo = _make_spec(
        id="PROMOTE-001",
        title="Promote billing stack to main",
        promote_from="feat/billing",
        target_branch="main",
    )
    m1 = _make_spec(id="FIX-001", title="Billing part A", kind=SpecKind.FIX, owner="alice")
    m2 = _make_spec(id="FIX-002", title="Billing | part B", kind=SpecKind.FIX, owner="bob")
    rows = [
        PromotionMemberRow("FIX-001", "Billing part A", "alice", 11, "aaaa1111bbbb2222"),
        PromotionMemberRow("FIX-002", "Billing | part B", "bob", 12, "cccc3333dddd4444"),
    ]
    ctx = PrReportContext(
        run_id="run-promo",
        stage="converge",
        branch_name="feat/billing",
        head_sha="eeee5555ffff6666",
        changed_files=("app/billing_a.py", "app/billing_b.py"),
        path_boundary_passed=True,
        review_status="passed",
        review_rounds=1,
        review_label="Holistic Promotion Review",
        verify_cmd="pytest -q",
        verify_status="passed",
        verify_exit_code=0,
        verify_duration_ms=2500,
        verify_with_trial_merge=True,
        remote_ci_status="passed",
        base_sync_strategy="trial_merge",
    )

    body = render_promotion_pr_body_structured(promo, [m1, m2], member_rows=rows, ctx=ctx)
    assert validate_pr_body(body).ok is True
    assert "<!--" not in body
    assert "### Included Specs (2)" in body
    assert "| `FIX-001` | Billing part A | alice | #11 | `aaaa1111` |" in body
    assert "| `FIX-002` | Billing \\| part B | bob | #12 | `cccc3333` |" in body
    assert "git revert -m 1 <merge_sha>" in body
    assert "delete_source_branch=False" in body
    assert "Holistic Promotion Review: **Passed**" in body
    assert "(trial merge against target branch)" in body

    minimal = render_promotion_pr_body_structured(
        promo,
        [m1, m2],
        member_rows=rows,
        ctx=ctx,
        config=PrReportConfig(format="minimal"),
    )
    assert "Consolidated Promotion Pull Request for **PROMOTE-001**" in minimal
    assert "### Included Specs (2)" in minimal
    assert "## Performance" not in minimal
