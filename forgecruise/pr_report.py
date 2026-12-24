"""Stdlib-only PR description validator, coding-notes parser, and structured PR renderer.

This module intentionally uses ONLY Python 3.12 standard-library imports at runtime so
`.github/workflows/pr-description.yml` can execute `python3 forgecruise/pr_report.py --check`
with `actions/checkout@v4` sparse-checkout and zero `pip install`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from forgecruise.config import PrReportConfig
    from forgecruise.models import SpecContract

DEFAULT_REQUIRED_SECTIONS: tuple[str, ...] = (
    "Problem & Why",
    "Performance",
    "Risk & Rollback",
)
DEFAULT_MAX_BODY_LENGTH = 65_536
DEFAULT_MAX_BODY_BYTES = 48 * 1024
DEFAULT_MAX_CHANGED_FILES = 30

_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*))?$")
_INDENTED_CODE_RE = re.compile(r"^(?: {4}|\t)")

_PLACEHOLDER_WORDS: frozenset[str] = frozenset(
    {
        "n/a",
        "na",
        "none",
        "no",
        "nothing",
        "tbd",
        "todo",
        "tba",
        "wip",
        "-",
        "--",
        "---",
        "...",
        "placeholder",
        "fill in",
        "<concrete reason>",
        "<reason>",
    }
)

_UNFINISHED_NONE_BECAUSE_RE = re.compile(
    r"^(?:none|no|n/a|na)(?:\s*,\s*|\s+)because\b(.*)$",
    re.IGNORECASE,
)
_NA_PREFIX_RE = re.compile(r"(?:n/a|na|none)\s*[—–:\-,]+\s*", re.IGNORECASE)
_RISK_LEVEL_LINE_RE = re.compile(
    r"^(?:[-*+]\s+)?(?:\*\*|__)?level(?:\*\*|__)?\s*:?\s*(?:\*\*|__)?\s*(.*)$",
    re.IGNORECASE,
)
_RISK_FIELD_LINE_RE = re.compile(
    r"^(?:[-*+]\s+)?(?:\*\*|__)?(blast\s+radius|rollback|risk|mitigation)(?:\*\*|__)?\s*:?\s*(?:\*\*|__)?\s*(.*)$",
    re.IGNORECASE,
)
_RISK_LEVEL_VALUES: frozenset[str] = frozenset({"low", "medium", "high"})

_PR_NOTES_FENCE_RE = re.compile(
    r"(?:^|\n) {0,3}(`{3,}|~{3,})[ \t]*forgecruise-pr-notes[ \t]*\n"
    r"([\s\S]*?)\n {0,3}\1[ \t]*(?=\n|$)",
    re.IGNORECASE,
)

# Secret redaction patterns aligned with `forgecruise/projections.py` (PR #53).
_SECRET_TOKEN_RE = re.compile(
    r"(?:"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|PRIVATE-TOKEN:\s*\S+"
    r"|Authorization:\s*\S+(?:\s+\S+)?"
    r"|(?-i:Bearer)\s+[A-Za-z0-9._\-+/=]{6,}"
    r"|\bBasic\s+(?-i:(?=[A-Za-z0-9+/]*[0-9A-Z+/=]))(?-i:[a-zA-Z0-9+/]{6,}={0,2})"
    r"|gh[pousr]_[A-Za-z0-9_]{10,}"
    r"|github_pat_[A-Za-z0-9_]{10,}"
    r"|gl(?:pat|rt|dt|cbt|oas|ft)-[A-Za-z0-9_\-]{6,}"
    r"|ATBB[A-Za-z0-9_\-]{6,}"
    r"|ATCTT[A-Za-z0-9_\-=]{6,}"
    r"|BBDC-[A-Za-z0-9_\-]{6,}"
    r"|\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}\b"
    r"|\bAIza[0-9A-Za-z_-]{35}"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r")",
    re.IGNORECASE,
)
_CREDENTIAL_ARG_RE = re.compile(
    r"(?<![\w-])((?:\w+_)?(?:token|password|secret|api_key)=|"
    r"--(?:token|password|secret|api-key)(?:=|[ \t]+))"
    r"""(?:"[^"\n]*"|'[^'\n]*'|[^\s`]+)""",
    re.IGNORECASE,
)
_URL_USERINFO_RE = re.compile(r"(https?|ssh)://([^/\s]+)@", re.IGNORECASE)

_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_HTML_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style)\b[^>]*>[\s\S]*?</\1\s*>",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^<>]*?)?/?>")

_DIFF_GIT_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_DIFF_PLUS_HEADER_RE = re.compile(r"^\+\+\+ (?:b/(.+)|(/dev/null))$")

_SPEC_SECTION_ALIASES: dict[str, str] = {
    "goal": "Goal",
    "scope & non-goals": "Scope & Non-Goals",
    "scope and non-goals": "Scope & Non-Goals",
    "scope": "Scope & Non-Goals",
    "acceptance criteria": "Acceptance Criteria",
    "problem": "Problem",
    "problem & why": "Problem",
    "problem statement": "Problem",
    "why": "Why",
    "motivation": "Why",
    "rationale": "Why",
    "performance": "Performance",
    "performance impact": "Performance",
    "risk": "Risk",
    "risks": "Risk",
    "risk & rollback": "Risk",
}

_UI_EXTENSIONS: frozenset[str] = frozenset(
    {".tsx", ".jsx", ".css", ".scss", ".sass", ".less", ".html", ".vue", ".svelte"}
)
_UI_PREFIXES: tuple[str, ...] = ("web/", "ui/", "frontend/")
_DEFAULT_PROTECTED_PREFIXES: tuple[str, ...] = ("tests/", ".github/", ".forgecruise/")
_API_SCHEMA_MARKERS: tuple[str, ...] = (
    "/api/",
    "api/",
    "schema",
    "openapi",
    "models.py",
    "store.py",
    "migrations/",
    ".sql",
    ".proto",
)
_CONFIG_CI_MARKERS: tuple[str, ...] = (
    ".github/",
    "config.py",
    "config.yaml",
    "workspace.yaml",
    "pyproject.toml",
    "package.json",
    "dockerfile",
)
_SECURITY_BOUNDARY_MARKERS: tuple[str, ...] = (
    "workspace.py",
    "handoff.py",
    "hosts/",
    "bot_setup.py",
    ".github/workflows/",
    "auth",
    "security",
)


@dataclass(frozen=True)
class PrBodyValidationResult:
    """Outcome of validating a Pull Request Markdown description."""

    ok: bool
    errors: list[str] = field(default_factory=list)
    checked_sections: tuple[str, ...] = ()


@dataclass(frozen=True)
class CodingPrNotes:
    """Optional, strictly non-authoritative narrative notes emitted by the Coding Agent."""

    eli5: str = ""
    problem_and_why: str = ""
    what_changed: list[str] = field(default_factory=list)
    performance: str = ""
    risk_notes: str = ""
    unverified: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DiffFileStat:
    """Per-file line change statistics extracted from unified diff output."""

    path: str
    added: int = 0
    removed: int = 0
    is_binary: bool = False


@dataclass(frozen=True)
class DiffSummary:
    """Deterministic diff statistics and boundary flags computed by the control plane."""

    files: list[DiffFileStat] = field(default_factory=list)
    total_files: int = 0
    total_added: int = 0
    total_removed: int = 0
    truncated_files: int = 0
    touches_ui: bool = False
    touches_tests: bool = False
    touches_api_or_schema: bool = False
    touches_config_or_ci: bool = False
    touches_protected: bool = False


@dataclass(frozen=True)
class PromotionMemberRow:
    """Control-plane summary row for a merged member Spec included in a Promotion PR."""

    spec_id: str
    title: str
    owner: str | None = None
    pr_number: int | None = None
    merge_sha: str | None = None


@dataclass(frozen=True)
class PrReportContext:
    """Deterministic control-plane facts passed to autonomous PR body renderers."""

    run_id: str | None = None
    stage: str = "converge"
    branch_name: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    diff_text: str = ""
    changed_files: list[str] = field(default_factory=list)
    protected_paths: list[str] = field(default_factory=list)
    protected_target_branch: bool = False
    path_boundary_passed: bool | None = None
    path_boundary_reason: str = ""
    verify_cmd: str | None = None
    verify_status: str = "pending"
    verify_exit_code: int | None = None
    verify_duration_ms: int | None = None
    verify_mode: str | None = None
    remote_ci_status: str = "pending"
    remote_ci_summary: str = ""
    review_status: str = "pending"
    review_label: str = "Independent Review"
    review_rounds: int = 0
    review_summary: str = ""
    review_blocking_count: int = 0
    review_non_blocking_count: int = 0
    review_refuted_count: int = 0
    autofix_rounds: int = 0
    lessons_used_in_coding: list[str] = field(default_factory=list)
    merge_strategy: str | None = None
    coding_notes: CodingPrNotes | None = None
    is_final: bool = False


# ----------------------------------------------------------------------
# Markdown-Aware Section Extraction & Validation
# ----------------------------------------------------------------------


def _normalize_heading_key(title: str) -> str:
    return re.sub(r"\s+", " ", title.strip()).lower()


def _heading_title(match: re.Match[str]) -> str:
    title = (match.group(2) or "").rstrip()
    prefix = title.rstrip("#")
    return prefix.rstrip() if not prefix or prefix[-1] in " \t" else title


def _strip_comments_preserving_inline_code(line: str, in_comment: bool) -> tuple[str, bool]:
    """Remove HTML comments from `line` while keeping inline backtick code spans verbatim."""
    out: list[str] = []
    pos = 0
    n = len(line)

    while pos < n:
        if in_comment:
            end_idx = line.find("-->", pos)
            if end_idx == -1:
                return "".join(out), True
            in_comment = False
            pos = end_idx + 3
            continue

        ch = line[pos]
        if ch == "`":
            tick_end = pos
            while tick_end < n and line[tick_end] == "`":
                tick_end += 1
            tick_len = tick_end - pos
            ticks = "`" * tick_len
            search = tick_end
            close_idx = -1
            while search < n:
                found = line.find(ticks, search)
                if found == -1:
                    break
                before_ok = found == 0 or line[found - 1] != "`"
                after_pos = found + tick_len
                after_ok = after_pos >= n or line[after_pos] != "`"
                if before_ok and after_ok:
                    close_idx = found
                    break
                search = found + 1
            if close_idx != -1:
                out.append(line[pos : close_idx + tick_len])
                pos = close_idx + tick_len
            else:
                out.append(ticks)
                pos = tick_end
            continue

        if line.startswith("<!--", pos):
            end_idx = line.find("-->", pos + 4)
            if end_idx == -1:
                in_comment = True
                break
            out.append(" ")
            pos = end_idx + 3
            continue

        out.append(ch)
        pos += 1

    return "".join(out), in_comment


def _extract_markdown_sections(text: str, *, include_code_in_body: bool = False) -> dict[str, str]:
    """Parse level-1/2 Markdown sections while ignoring fenced/indented code and HTML comments."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    sections: dict[str, list[str]] = {}
    current_key: str | None = None
    in_fence: tuple[str, int] | None = None
    in_comment = False

    for line in lines:
        if in_fence is not None:
            fence_char, fence_len = in_fence
            stripped = line.lstrip(" ")
            leading_spaces = len(line) - len(stripped)
            if (
                leading_spaces <= 3
                and stripped.startswith(fence_char * fence_len)
                and set(stripped.rstrip(" \t")) == {fence_char}
            ):
                in_fence = None
            elif include_code_in_body and current_key is not None:
                sections[current_key].append(line)
            continue

        if not in_comment:
            fence_match = _FENCE_OPEN_RE.match(line)
            if fence_match is not None:
                fence_token = fence_match.group(1)
                info_str = fence_match.group(2)
                if fence_token[0] == "~" or "`" not in info_str:
                    in_fence = (fence_token[0], len(fence_token))
                    if include_code_in_body and current_key is not None:
                        sections[current_key].append(line)
                    continue

            if _INDENTED_CODE_RE.match(line):
                if include_code_in_body and current_key is not None:
                    sections[current_key].append(line)
                continue

        was_comment = in_comment
        cleaned, in_comment = _strip_comments_preserving_inline_code(line, in_comment)
        heading_match = (
            None if was_comment or not _HEADING_RE.match(line) else _HEADING_RE.match(cleaned)
        )
        if heading_match is not None:
            level = len(heading_match.group(1))
            title = _heading_title(heading_match)
            if level <= 2:
                current_key = _normalize_heading_key(title)
                sections.setdefault(current_key, [])
                continue
            # Level 3+ subheadings stay inside the active H2 section, but do not count
            # as prose answers on their own unless include_code_in_body is requested.
            if include_code_in_body and current_key is not None:
                sections[current_key].append(cleaned)
            continue

        if current_key is not None:
            sections[current_key].append(cleaned)

    return {key: "\n".join(val_lines).strip() for key, val_lines in sections.items()}


def _strip_markdown_decorations(text: str) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"^(?:>\s*)+", "", cleaned)
    cleaned = re.sub(r"^[-*+]\s+(?:\[[ xX]\]\s+)?", "", cleaned)
    cleaned = cleaned.replace("**", "").replace("__", "")
    return cleaned.strip()


def _is_placeholder_text(text: str) -> bool:
    """Return True if `text` is empty or consists only of bare placeholder tokens."""
    stripped = _strip_markdown_decorations(text)
    if not stripped:
        return True

    # Strip trailing punctuation/dashes/backticks for bare token checks.
    trimmed = stripped.strip(" .,:;!—–-_()[]{}\"'`")
    if not trimmed:
        return True
    lower = re.sub(r"\s+", " ", trimmed).lower()
    if lower in _PLACEHOLDER_WORDS:
        return True

    # Consume repeated prefixes without recursion on PR-controlled text.
    value = stripped.strip("`")
    pos = 0
    while match := _NA_PREFIX_RE.match(value, pos):
        pos = match.end()
    if pos:
        remainder = _strip_markdown_decorations(value[pos:]).strip(" .,:;!—–-_()[]{}\"'`")
        return not remainder or remainder.lower() in _PLACEHOLDER_WORDS

    return False


def _validate_performance_content(content: str) -> str | None:
    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    if not lines:
        return (
            "Section `## Performance` is empty; "
            "explain performance impact or complete `None, because <reason>`."
        )

    meaningful_lines: list[str] = []
    for line in lines:
        stripped = _strip_markdown_decorations(line)
        if not stripped:
            continue
        unfinished = _UNFINISHED_NONE_BECAUSE_RE.match(stripped.strip("`"))
        if unfinished is not None:
            reason = unfinished.group(1).strip(" .,:;!—–-_`")
            if not reason or _is_placeholder_text(reason):
                return (
                    "Section `## Performance` has an unfinished `None, because` statement; "
                    "add a concrete reason explaining why performance impact is negligible."
                )
            meaningful_lines.append(stripped)
            continue
        if not _is_placeholder_text(stripped):
            meaningful_lines.append(stripped)

    if not meaningful_lines:
        return (
            "Section `## Performance` contains only placeholder text; "
            "describe performance impact or complete `None, because <reason>`."
        )
    return None


def _validate_risk_content(content: str) -> str | None:
    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    if not lines:
        return "Section `## Risk & Rollback` is empty; specify blast radius and rollback guidance."

    substantive_count = 0
    explicit_placeholder_fields: list[str] = []

    for line in lines:
        level_match = _RISK_LEVEL_LINE_RE.match(line)
        if level_match is not None:
            level_val = level_match.group(1).strip(" .,:;!—–-_")
            # A bare `**Level:** Low` without blast radius / rollback details is not enough alone,
            # but extra substantive prose on the same line counts.
            if (
                level_val
                and level_val.lower() not in _RISK_LEVEL_VALUES
                and not _is_placeholder_text(level_val)
            ):
                substantive_count += 1
            continue

        field_match = _RISK_FIELD_LINE_RE.match(line)
        if field_match is not None:
            field_label = field_match.group(1).strip()
            field_val = field_match.group(2).strip()
            if not field_val:
                continue
            if _is_placeholder_text(field_val):
                explicit_placeholder_fields.append(field_label)
                continue
            substantive_count += 1
            continue

        if not _is_placeholder_text(line):
            substantive_count += 1

    if substantive_count == 0:
        return (
            "Section `## Risk & Rollback` requires a concrete risk, blast radius, or rollback "
            "statement (bare `**Level:**` with empty or placeholder bullets is not sufficient)."
        )
    if explicit_placeholder_fields:
        joined = ", ".join(explicit_placeholder_fields)
        return f"Section `## Risk & Rollback` contains placeholder value(s) for: {joined}."
    return None


def _validate_generic_section(section_name: str, content: str) -> str | None:
    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    if not lines:
        return f"Section `## {section_name}` is empty."
    if not any(not _is_placeholder_text(line) for line in lines):
        return f"Section `## {section_name}` contains only placeholder text."
    return None


def validate_pr_body(
    body: str,
    *,
    required_sections: tuple[str, ...] = DEFAULT_REQUIRED_SECTIONS,
    max_body_length: int = DEFAULT_MAX_BODY_LENGTH,
) -> PrBodyValidationResult:
    """Validate that required PR description sections exist and contain non-placeholder answers."""
    if body is None or not body.strip():
        return PrBodyValidationResult(
            ok=False,
            errors=["PR description is empty."],
            checked_sections=tuple(required_sections),
        )
    if len(body) > max_body_length:
        return PrBodyValidationResult(
            ok=False,
            errors=[
                f"PR description length ({len(body)} chars) exceeds maximum "
                f"allowed length ({max_body_length} chars)."
            ],
            checked_sections=tuple(required_sections),
        )

    sections = _extract_markdown_sections(body, include_code_in_body=False)
    errors: list[str] = []

    for section_name in required_sections:
        key = _normalize_heading_key(section_name)
        if key not in sections:
            errors.append(f"Missing required section heading: `## {section_name}`.")
            continue

        content = sections[key]
        if "performance" in key:
            err = _validate_performance_content(content)
        elif "risk" in key:
            err = _validate_risk_content(content)
        else:
            err = _validate_generic_section(section_name, content)
        if err is not None:
            errors.append(err)

    return PrBodyValidationResult(
        ok=not errors,
        errors=errors,
        checked_sections=tuple(required_sections),
    )


# ----------------------------------------------------------------------
# Secret Scrubbing, HTML Stripping & Coding PR Notes Parser
# ----------------------------------------------------------------------


def _scrub_pr_text(text: str, *, secrets: Sequence[str] = ()) -> str:
    """Scrub explicit secrets, PR #53 token patterns, and URL userinfo (preserving ssh://git@)."""
    if not text:
        return ""
    cleaned = text
    for secret in secrets:
        if not secret:
            continue
        cleaned = cleaned.replace(secret, "[REDACTED]")
        quoted = urllib.parse.quote(secret, safe="")
        if quoted and quoted != secret:
            cleaned = cleaned.replace(quoted, "[REDACTED]")
    cleaned = _CREDENTIAL_ARG_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _SECRET_TOKEN_RE.sub("[REDACTED]", cleaned)
    cleaned = _URL_USERINFO_RE.sub(
        lambda m: m.group() if m.group().lower() == "ssh://git@" else f"{m.group(1)}://[REDACTED]@",
        cleaned,
    )
    return cleaned


def _strip_html_comment_markers(text: str) -> str:
    """Remove closed HTML comments and neutralize any remaining lone `<!--` / `-->` markers."""
    cleaned = _HTML_COMMENT_RE.sub("", text)
    while "<!--" in cleaned or "-->" in cleaned:
        cleaned = cleaned.replace("<!--", "").replace("-->", "")
    return cleaned


def _sanitize_markdown_prose(
    text: str,
    *,
    secrets: Sequence[str] = (),
    max_chars: int = 800,
    single_line: bool = False,
) -> str:
    """Scrub secrets, strip raw HTML and injected headings, and bound length."""
    if not text:
        return ""
    cleaned = _scrub_pr_text(text, secrets=secrets)
    cleaned = _HTML_SCRIPT_STYLE_RE.sub("", cleaned)
    cleaned = _HTML_COMMENT_RE.sub("", cleaned)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    cleaned = _strip_html_comment_markers(cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")

    sanitized_lines: list[str] = []
    for raw_line in cleaned.split("\n"):
        line = raw_line.strip()
        while line:
            # Prevent Coding Agent prose from spoofing Markdown fences or headings,
            # including nested prefixes like `# ## Heading` or `# ```markdown`.
            if line.startswith(("```", "~~~")):
                line = ""
                break
            next_line = re.sub(r"^(?:#{1,6}(?:[ \t]+|$))+", "", line).lstrip()
            if next_line == line:
                break
            line = next_line
        if line:
            sanitized_lines.append(line)

    joined = " ".join(sanitized_lines) if single_line else "\n".join(sanitized_lines)
    joined = joined.strip()
    if len(joined) > max_chars:
        joined = joined[: max(0, max_chars - 3)].rstrip() + "..."
    return joined


def _coerce_string_field(
    value: Any, *, secrets: Sequence[str], max_chars: int, single_line: bool = False
) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        raw = value
    elif isinstance(value, list):
        parts = [str(item).strip() for item in value if isinstance(item, (str, int, float))]
        raw = " ".join(p for p in parts if p)
    else:
        return ""
    return _sanitize_markdown_prose(
        raw, secrets=secrets, max_chars=max_chars, single_line=single_line
    )


def _coerce_list_field(
    value: Any, *, secrets: Sequence[str], max_items: int = 10, max_item_chars: int = 300
) -> list[str]:
    raw_items: list[str] = []
    if isinstance(value, str):
        for ln in value.replace("\r\n", "\n").splitlines():
            stripped = re.sub(r"^[-*+]\s+", "", ln.strip())
            if stripped:
                raw_items.append(stripped)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                raw_items.append(re.sub(r"^[-*+]\s+", "", item.strip()))
    else:
        return []

    cleaned_items: list[str] = []
    for item in raw_items:
        cleaned = _sanitize_markdown_prose(
            item, secrets=secrets, max_chars=max_item_chars, single_line=True
        )
        if cleaned:
            cleaned_items.append(cleaned)
        if len(cleaned_items) >= max_items:
            break
    return cleaned_items


def parse_coding_pr_notes(
    raw_output: str,
    *,
    secrets: Sequence[str] = (),
) -> CodingPrNotes | None:
    """Fail-safely parse the last fenced ```` ```forgecruise-pr-notes ```` JSON block."""
    if not raw_output:
        return None
    normalized = raw_output[-DEFAULT_MAX_BODY_LENGTH:].replace("\r\n", "\n").replace("\r", "\n")
    matches = list(_PR_NOTES_FENCE_RE.finditer(normalized))
    if not matches:
        return None

    payload_text = matches[-1].group(2).strip()
    if not payload_text:
        return None

    try:
        parsed = json.loads(payload_text)
        # JSON accepts lone surrogate escapes that cannot be published as UTF-8.
        json.dumps(parsed, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None

    eli5 = _coerce_string_field(
        parsed.get("eli5"), secrets=secrets, max_chars=600, single_line=True
    )
    problem_and_why = _coerce_string_field(
        parsed.get("problem_and_why"), secrets=secrets, max_chars=1200
    )
    what_changed = _coerce_list_field(
        parsed.get("what_changed"), secrets=secrets, max_items=12, max_item_chars=300
    )
    performance = _coerce_string_field(parsed.get("performance"), secrets=secrets, max_chars=600)
    risk_notes = _coerce_string_field(
        parsed.get("risk_notes"), secrets=secrets, max_chars=800, single_line=True
    )
    unverified = _coerce_list_field(
        parsed.get("unverified"), secrets=secrets, max_items=10, max_item_chars=300
    )

    if not any((eli5, problem_and_why, what_changed, performance, risk_notes, unverified)):
        return None

    return CodingPrNotes(
        eli5=eli5,
        problem_and_why=problem_and_why,
        what_changed=what_changed,
        performance=performance,
        risk_notes=risk_notes,
        unverified=unverified,
    )


# ----------------------------------------------------------------------
# Spec Section Extraction, Unified Diff Summary & Risk Assessment
# ----------------------------------------------------------------------


def parse_spec_sections(body_markdown: str) -> dict[str, str]:
    """Extract canonical Spec Markdown sections (`Goal`, `Scope & Non-Goals`, etc.)."""
    if not body_markdown or not body_markdown.strip():
        return {}

    normalized = body_markdown.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    raw_sections: dict[str, list[str]] = {}
    current_label: str | None = None
    in_fence: tuple[str, int] | None = None

    for line in lines:
        if in_fence is not None:
            fence_char, fence_len = in_fence
            stripped = line.lstrip(" ")
            if (
                len(line) - len(stripped) <= 3
                and stripped.startswith(fence_char * fence_len)
                and set(stripped.rstrip(" \t")) == {fence_char}
            ):
                in_fence = None
            if current_label is not None:
                raw_sections[current_label].append(line)
            continue

        fence_match = _FENCE_OPEN_RE.match(line)
        if fence_match is not None:
            fence_token = fence_match.group(1)
            info_str = fence_match.group(2)
            if fence_token[0] == "~" or "`" not in info_str:
                in_fence = (fence_token[0], len(fence_token))
                if current_label is not None:
                    raw_sections[current_label].append(line)
                continue

        heading_match = _HEADING_RE.match(line)
        if heading_match is not None and len(heading_match.group(1)) <= 2:
            raw_title = _heading_title(heading_match)
            norm_key = _normalize_heading_key(raw_title)
            current_label = _SPEC_SECTION_ALIASES.get(norm_key, raw_title)
            raw_sections.setdefault(current_label, [])
            continue

        if current_label is not None:
            raw_sections[current_label].append(line)

    result: dict[str, str] = {}
    for label, section_lines in raw_sections.items():
        cleaned = _HTML_COMMENT_RE.sub("", "\n".join(section_lines)).strip()
        if cleaned:
            result[label] = cleaned
    return result


def _normalize_repo_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _matches_prefix(path: str, prefix: str) -> bool:
    norm_path = _normalize_repo_path(path)
    norm_prefix = _normalize_repo_path(prefix)
    if not norm_prefix:
        return False
    if norm_prefix.endswith("/"):
        return norm_path.startswith(norm_prefix)
    return norm_path == norm_prefix or norm_path.startswith(f"{norm_prefix}/")


def _is_test_path(path: str) -> bool:
    norm = _normalize_repo_path(path).lower()
    name = Path(norm).name
    return (
        norm.startswith(("tests/", "test/"))
        or "/tests/" in norm
        or name.startswith("test_")
        or name.endswith(("_test.py", ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
    )


def _is_ui_path(path: str) -> bool:
    norm = _normalize_repo_path(path).lower()
    if norm.startswith(_UI_PREFIXES):
        return True
    suffix = Path(norm).suffix
    return suffix in _UI_EXTENSIONS and not norm.startswith("docs/")


def _is_api_or_schema_path(path: str) -> bool:
    norm = _normalize_repo_path(path).lower()
    return any(marker in norm for marker in _API_SCHEMA_MARKERS)


def _is_config_or_ci_path(path: str) -> bool:
    norm = _normalize_repo_path(path).lower()
    if any(marker in norm for marker in _CONFIG_CI_MARKERS):
        return True
    return norm.endswith((".yml", ".yaml")) and not norm.startswith("specs/")


def _is_security_boundary_path(path: str) -> bool:
    norm = _normalize_repo_path(path).lower()
    return any(marker in norm for marker in _SECURITY_BOUNDARY_MARKERS)


def compute_diff_summary(
    diff_text: str,
    changed_files: Sequence[str],
    *,
    max_files: int = DEFAULT_MAX_CHANGED_FILES,
    protected_paths: Sequence[str] = (),
) -> DiffSummary:
    """Compute per-file unified diff stats and deterministic boundary flags."""
    stats_map: dict[str, list[int]] = {}  # path -> [added, removed, is_binary_int]
    current_path: str | None = None

    in_hunk = False
    if diff_text:
        for line in diff_text.replace("\r\n", "\n").split("\n"):
            git_match = _DIFF_GIT_HEADER_RE.match(line)
            if git_match is not None:
                in_hunk = False
                b_path = _normalize_repo_path(git_match.group(2))
                current_path = b_path
                stats_map.setdefault(current_path, [0, 0, 0])
                continue

            if line.startswith("@@ "):
                in_hunk = True
            if not in_hunk and line.startswith("+++ "):
                plus_match = _DIFF_PLUS_HEADER_RE.match(line)
                if plus_match is not None and plus_match.group(1):
                    current_path = _normalize_repo_path(plus_match.group(1))
                    stats_map.setdefault(current_path, [0, 0, 0])
                continue

            if not in_hunk and line.startswith("--- "):
                continue

            if current_path is None:
                continue

            if line.startswith("Binary files ") or line == "GIT binary patch":
                stats_map[current_path][2] = 1
                continue

            if line.startswith("+"):
                stats_map[current_path][0] += 1
            elif line.startswith("-"):
                stats_map[current_path][1] += 1

    ordered_paths: list[str] = []
    seen: set[str] = set()
    for raw_path in changed_files:
        norm = _normalize_repo_path(raw_path)
        if norm and norm not in seen:
            seen.add(norm)
            ordered_paths.append(norm)
    for diff_path in stats_map:
        if diff_path and diff_path not in seen:
            seen.add(diff_path)
            ordered_paths.append(diff_path)

    all_stats = [
        DiffFileStat(
            path=path,
            added=stats_map[path][0] if path in stats_map else 0,
            removed=stats_map[path][1] if path in stats_map else 0,
            is_binary=bool(stats_map[path][2]) if path in stats_map else False,
        )
        for path in ordered_paths
    ]

    effective_protected = tuple(protected_paths) if protected_paths else _DEFAULT_PROTECTED_PREFIXES
    touches_ui = any(_is_ui_path(item.path) for item in all_stats)
    touches_tests = any(_is_test_path(item.path) for item in all_stats)
    touches_api_or_schema = any(_is_api_or_schema_path(item.path) for item in all_stats)
    touches_config_or_ci = any(_is_config_or_ci_path(item.path) for item in all_stats)
    touches_protected = any(
        any(_matches_prefix(item.path, pref) for pref in effective_protected) for item in all_stats
    )

    cap = max(1, int(max_files))
    listed = all_stats[:cap]
    return DiffSummary(
        files=listed,
        total_files=len(all_stats),
        total_added=sum(item.added for item in all_stats),
        total_removed=sum(item.removed for item in all_stats),
        truncated_files=max(0, len(all_stats) - len(listed)),
        touches_ui=touches_ui,
        touches_tests=touches_tests,
        touches_api_or_schema=touches_api_or_schema,
        touches_config_or_ci=touches_config_or_ci,
        touches_protected=touches_protected,
    )


def derive_risk_assessment(
    spec: SpecContract,
    ctx: PrReportContext | None,
    diff_summary: DiffSummary,
) -> tuple[str, list[str], str]:
    """Deterministically classify PR risk level, blast radius, and rollback instructions."""
    is_promotion = bool(getattr(spec, "promote_from", None))
    target_branch = str(getattr(spec, "target_branch", "main"))
    promote_from = getattr(spec, "promote_from", None)
    auth_protected = list(getattr(spec, "authorized_protected_paths", []) or [])
    allowed_paths = list(getattr(spec, "allowed_paths", []) or [])

    is_protected_branch = (
        ctx.protected_target_branch
        if ctx is not None and ctx.protected_target_branch
        else (target_branch in {"main", "master"} or target_branch.startswith("release/"))
    )

    all_paths = (
        list(ctx.changed_files)
        if ctx is not None and ctx.changed_files
        else [item.path for item in diff_summary.files]
    )
    touches_security = any(_is_security_boundary_path(p) for p in all_paths)
    touches_auth_protected = bool(auth_protected) and (
        not all_paths
        or any(any(_matches_prefix(path, pref) for pref in auth_protected) for path in all_paths)
    )
    total_lines = diff_summary.total_added + diff_summary.total_removed
    total_files = diff_summary.total_files

    high_signals = 0
    if is_promotion and is_protected_branch:
        high_signals += 1
    if diff_summary.touches_api_or_schema and is_protected_branch:
        high_signals += 1
    if touches_security and is_protected_branch:
        high_signals += 1
    if total_lines >= 500 or total_files >= 15:
        high_signals += 1

    if high_signals >= 2 or (
        is_promotion and (diff_summary.touches_api_or_schema or touches_security)
    ):
        level = "High"
    elif (
        is_promotion
        or is_protected_branch
        or touches_auth_protected
        or diff_summary.touches_api_or_schema
        or diff_summary.touches_config_or_ci
        or touches_security
        or total_lines >= 200
        or total_files >= 8
    ):
        level = "Medium"
    else:
        level = "Low"

    blast_points: list[str] = []
    branch_desc = f"`{target_branch}` ({'protected' if is_protected_branch else 'non-protected'})"
    if is_promotion and promote_from:
        blast_points.append(f"Consolidated promotion from `{promote_from}` into {branch_desc}.")
    else:
        blast_points.append(f"Targets {branch_desc}.")

    if total_files > 0:
        blast_points.append(
            f"Modifies {total_files} file(s) "
            f"(+{diff_summary.total_added}/-{diff_summary.total_removed} lines)."
        )
    elif allowed_paths:
        blast_points.append(
            f"Scoped to allowed paths: {', '.join(f'`{p}`' for p in allowed_paths[:6])}."
        )

    crossings: list[str] = []
    if diff_summary.touches_api_or_schema:
        crossings.append("API/model/store schema")
    if diff_summary.touches_config_or_ci:
        crossings.append("configuration/CI workflow")
    if touches_security:
        crossings.append("sandbox/host/handoff boundary")
    if touches_auth_protected:
        crossings.append(
            f"authorized protected paths ({', '.join(f'`{p}`' for p in auth_protected[:4])})"
        )
    if diff_summary.touches_ui:
        crossings.append("UI/web console")
    if crossings:
        blast_points.append(f"Crosses boundaries: {', '.join(crossings)}.")
    else:
        blast_points.append(
            "No SQLite schema, `fc/state`, OpenAPI, or cross-host boundary crossings detected."
        )

    merge_strategy = (
        ctx.merge_strategy
        if ctx is not None and ctx.merge_strategy
        else (
            getattr(spec.merge_strategy, "value", None)
            if getattr(spec, "merge_strategy", None)
            else None
        )
    )
    if merge_strategy == "merge" or (is_promotion and not merge_strategy):
        rollback = (
            f"Run `git revert -m 1 <merge_sha>` on `{target_branch}` to undo the merge commit."
        )
    elif merge_strategy == "rebase":
        rollback = f"Revert the rebased commits on `{target_branch}` in reverse order."
    else:
        rollback = f"Run `git revert <merge_sha>` on `{target_branch}`."
    if promote_from:
        rollback += f" Branch `{promote_from}` is retained (`delete_source_branch=False`)."

    return level, blast_points, rollback


# ----------------------------------------------------------------------
# Structured Autonomous PR Body Renderers
# ----------------------------------------------------------------------


def _first_sentence(text: str, *, max_chars: int = 260) -> str:
    cleaned = _sanitize_markdown_prose(text, max_chars=max_chars * 2, single_line=True)
    if not cleaned:
        return ""
    match = re.search(r"^(.+?[.!?。！？])(?:\s|$)", cleaned)
    sentence = match.group(1) if match else cleaned
    if len(sentence) > max_chars:
        sentence = sentence[: max_chars - 3].rstrip() + "..."
    return sentence


def _render_minimal_single_pr_body(spec: SpecContract) -> str:
    kind_val = getattr(spec.kind, "value", str(spec.kind))
    return (
        f"Autonomous Pull Request for **{spec.id}** (`{kind_val}`).\n\n"
        f"Target branch: `{spec.target_branch}`\n"
    )


def _render_included_specs_table(
    merged_members: Sequence[SpecContract],
    member_rows: Sequence[PromotionMemberRow],
    *,
    promote_from: str | None,
    max_rows: int | None = None,
) -> str:
    rows = list(member_rows)
    if not rows and merged_members:
        rows = [
            PromotionMemberRow(
                spec_id=member.id,
                title=member.title,
                owner=member.owner,
                pr_number=None,
                merge_sha=None,
            )
            for member in merged_members
        ]

    if not rows:
        src = promote_from or "integration-branch"
        return f"_No merged member Specs recorded; promoting commits directly from `{src}`._"

    total = len(rows)
    shown = rows if max_rows is None else rows[: max(1, max_rows)]
    lines = [
        f"### Included Specs ({total})",
        "",
        "| Spec | Title | Owner | Sub-PR | Merge SHA |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in shown:
        sub_pr = f"#{row.pr_number}" if row.pr_number is not None else "-"
        sha = f"`{row.merge_sha[:8]}`" if row.merge_sha else "-"
        title = row.title.replace("|", "\\|")
        owner = (row.owner or "-").replace("|", "\\|")
        lines.append(f"| `{row.spec_id}` | {title} | {owner} | {sub_pr} | {sha} |")
    if len(shown) < total:
        lines.append("")
        lines.append(f"_... and {total - len(shown)} more included Spec(s) omitted for length._")
    return "\n".join(lines)


def _render_minimal_promotion_pr_body(
    spec: SpecContract,
    merged_members: Sequence[SpecContract],
    member_rows: Sequence[PromotionMemberRow],
) -> str:
    header = (
        f"Consolidated Promotion Pull Request for **{spec.id}**: "
        f"`{spec.promote_from}` -> `{spec.target_branch}`."
    )
    table = _render_included_specs_table(
        merged_members, member_rows, promote_from=spec.promote_from
    )
    return f"{header}\n\n{table}"


def _format_duration(duration_ms: int | None) -> str:
    if duration_ms is None:
        return ""
    if duration_ms < 1000:
        return f"{duration_ms}ms"
    return f"{duration_ms / 1000.0:.2f}s"


def _build_verification_section(
    spec: SpecContract,
    ctx: PrReportContext | None,
    diff_summary: DiffSummary,
    notes: CodingPrNotes | None,
) -> str:
    verify_cmd = (ctx.verify_cmd if ctx and ctx.verify_cmd else None) or getattr(
        spec, "verify_cmd", None
    )
    safe_verify_cmd = " ".join(_scrub_pr_text(verify_cmd).splitlines()) if verify_cmd else None
    verify_cmd_label = f"`{safe_verify_cmd}`" if safe_verify_cmd else "configured `verify_cmd`"
    verify_status = ctx.verify_status if ctx is not None else "pending"
    verify_mode = ctx.verify_mode if ctx is not None else None
    mode_suffix = f" (`{verify_mode}`)" if verify_mode else ""
    dur_text = _format_duration(ctx.verify_duration_ms if ctx is not None else None)
    dur_suffix = f", {dur_text}" if dur_text else ""

    if verify_status == "passed":
        exit_val = ctx.verify_exit_code if ctx and ctx.verify_exit_code is not None else 0
        local_verify_line = (
            f"- **Local verification:** Passed — {verify_cmd_label}{mode_suffix} "
            f"(exit `{exit_val}`{dur_suffix})"
        )
        local_checked = True
    elif verify_status == "dispatch_passed":
        exit_val = ctx.verify_exit_code if ctx and ctx.verify_exit_code is not None else 0
        local_verify_line = (
            f"- **Local verification:** Dispatch local passed — {verify_cmd_label}{mode_suffix} "
            f"(exit `{exit_val}`{dur_suffix}); Converge verification **Pending**"
        )
        local_checked = False
    elif verify_status == "failed":
        exit_val = ctx.verify_exit_code if ctx and ctx.verify_exit_code is not None else 1
        local_verify_line = (
            f"- **Local verification:** Failed — {verify_cmd_label}{mode_suffix} "
            f"(exit `{exit_val}`{dur_suffix})"
        )
        local_checked = False
    else:
        local_verify_line = f"- **Local verification:** Pending — {verify_cmd_label}{mode_suffix}"
        local_checked = False

    remote_ci = ctx.remote_ci_status if ctx is not None else "pending"
    remote_summary = (
        _sanitize_markdown_prose(ctx.remote_ci_summary, single_line=True) if ctx is not None else ""
    )
    if remote_ci == "passed":
        ci_detail = f" ({remote_summary})" if remote_summary else ""
        ci_line = f"- **Remote CI checks:** Passed{ci_detail}"
        ci_checked = True
    elif remote_ci == "failed":
        ci_detail = f" ({remote_summary})" if remote_summary else ""
        ci_line = f"- **Remote CI checks:** Failed{ci_detail}"
        ci_checked = False
    elif remote_ci == "not_applicable":
        ci_line = "- **Remote CI checks:** Pending (not evaluated in local dispatch stage)"
        ci_checked = False
    else:
        ci_detail = f" ({remote_summary})" if remote_summary else ""
        ci_line = f"- **Remote CI checks:** Pending{ci_detail}"
        ci_checked = False

    pb_passed = ctx.path_boundary_passed if ctx is not None else None
    if pb_passed is True:
        pb_line = (
            f"- **Path boundary audit:** Passed ({diff_summary.total_files} "
            "changed file(s) within Spec contract)"
        )
    elif pb_passed is False:
        reason = (
            _scrub_pr_text(ctx.path_boundary_reason)
            if ctx and ctx.path_boundary_reason
            else "violation detected"
        )
        pb_line = f"- **Path boundary audit:** Failed ({reason})"
    else:
        pb_line = "- **Path boundary audit:** Pending"

    unverified_items: list[str] = []
    if verify_status == "dispatch_passed":
        unverified_items.append(
            "Shared Converge full verification and remote CI checks are still Pending."
        )
    elif not local_checked:
        unverified_items.append(
            "Local `verify_cmd` execution has not yet completed for this commit."
        )
    if not ci_checked:
        unverified_items.append("Remote host CI status checks have not yet settled as Passed.")
    if not diff_summary.touches_tests:
        unverified_items.append("No test files were modified in this diff.")
    if notes is not None and notes.unverified:
        for caveat in notes.unverified[:5]:
            unverified_items.append(f"{caveat} _(coding agent note)_")

    lines = [
        local_verify_line,
        ci_line,
        pb_line,
        "",
        f"- [{'x' if local_checked else ' '}] Control-plane `verify_cmd` passed",
        f"- [{'x' if ci_checked else ' '}] Host CI checks passed",
        f"- [{'x' if pb_passed is True else ' '}] Path boundary audit clean",
    ]
    if unverified_items:
        lines.append("")
        lines.append("**Unverified scope:**")
        for item in unverified_items:
            lines.append(f"- {item}")
    return "\n".join(lines)


def _build_review_section(
    spec: SpecContract,
    ctx: PrReportContext | None,
) -> str:
    review_label = ctx.review_label if ctx is not None else "Independent Review"
    review_status = ctx.review_status if ctx is not None else "pending"
    rounds = ctx.review_rounds if ctx is not None else 0
    autofix_rounds = ctx.autofix_rounds if ctx is not None else 0
    summary = (ctx.review_summary or "").strip() if ctx is not None else ""
    blocking = ctx.review_blocking_count if ctx is not None else 0
    non_blocking = ctx.review_non_blocking_count if ctx is not None else 0
    refuted = ctx.review_refuted_count if ctx is not None else 0
    lessons = list(ctx.lessons_used_in_coding) if ctx is not None else []
    pb_passed = ctx.path_boundary_passed if ctx is not None else None

    if review_status == "passed":
        status_text = f"Passed ({max(1, rounds)} round(s), {autofix_rounds} auto-fix round(s))"
        review_checked = True
    elif review_status == "dispatch_passed":
        status_text = (
            f"Dispatch local review passed ({max(1, rounds)} round(s), "
            f"{autofix_rounds} auto-fix round(s)); Converge Independent Review **Pending**"
        )
        review_checked = False
    elif review_status == "skipped":
        status_text = "Skipped (`integration_review: false`)"
        review_checked = False
    elif review_status == "failed":
        status_text = f"Failed ({max(1, rounds)} round(s), {blocking} blocking finding(s))"
        review_checked = False
    else:
        status_text = "Pending"
        review_checked = False

    lines = [
        f"- **{review_label}:** {status_text}",
        (
            "- **Epistemic Reviewer Isolation:** Enforced "
            "(`0 Lessons injected`; Coding PR notes excluded from review prompts)"
        ),
        (
            f"- **Findings summary:** {blocking} blocking, {non_blocking} non-blocking, "
            f"{refuted} refuted by Skeptic Verifier"
        ),
    ]
    if summary:
        safe_summary = _sanitize_markdown_prose(summary, max_chars=400, single_line=True)
        if safe_summary:
            lines.append(f"- **Reviewer verdict:** {safe_summary}")

    lessons_text = ", ".join(f"`{lid}`" for lid in lessons) if lessons else "None"
    lines.append(f"- **Coding/Auto-Fix lessons injected:** {lessons_text}")
    lines.extend(
        [
            "",
            (
                f"- [{'x' if pb_passed is True else ' '}] Small, focused diff respecting "
                "path boundaries and Core Architectural Invariants"
            ),
            (
                f"- [{'x' if review_checked else ' '}] {review_label} completed with "
                "Epistemic Reviewer Isolation (`0 Lessons injected`)"
            ),
            ("- [x] Zero legacy HTML metadata comments (`fc/state` is single source of truth)"),
        ]
    )
    return "\n".join(lines)


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _truncate_utf8_safe(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix = "\n... [truncated]"
    suffix_bytes = len(suffix.encode("utf-8"))
    if max_bytes <= suffix_bytes:
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    body = encoded[: max_bytes - suffix_bytes].decode("utf-8", errors="ignore").rstrip()
    # Drop a partial inline code span instead of exposing a dangling delimiter.
    if body.count("`") % 2:
        body = body.rsplit("`", 1)[0].rstrip()
    return f"{body}{suffix}"


def _render_report_sections(
    spec: SpecContract,
    *,
    ctx: PrReportContext | None,
    config: PrReportConfig | None,
    is_promotion: bool,
    merged_members: Sequence[SpecContract] = (),
    member_rows: Sequence[PromotionMemberRow] = (),
) -> str:
    include_diff_summary = bool(getattr(config, "include_diff_summary", True))
    max_files = int(getattr(config, "max_changed_files_listed", DEFAULT_MAX_CHANGED_FILES))
    max_body_bytes = int(getattr(config, "max_body_bytes", DEFAULT_MAX_BODY_BYTES))
    enable_notes = bool(getattr(config, "enable_coding_notes", True))

    notes = ctx.coding_notes if (ctx is not None and enable_notes) else None
    if notes is not None:
        notes = CodingPrNotes(
            eli5=notes.eli5,
            problem_and_why=notes.problem_and_why,
            what_changed=_coerce_list_field(notes.what_changed, secrets=()),
            performance=notes.performance,
            risk_notes=notes.risk_notes,
            unverified=_coerce_list_field(notes.unverified, secrets=()),
        )
    spec_sections = parse_spec_sections(getattr(spec, "body_markdown", "") or "")
    protected_paths = list(ctx.protected_paths) if ctx is not None else []
    diff_summary = compute_diff_summary(
        ctx.diff_text if ctx is not None else "",
        ctx.changed_files if ctx is not None else (),
        max_files=max_files,
        protected_paths=protected_paths,
    )

    kind_val = getattr(spec.kind, "value", str(spec.kind))
    branch_name = (
        ctx.branch_name
        if ctx is not None and ctx.branch_name
        else (
            spec.promote_from if is_promotion and spec.promote_from else f"fc/{spec.id}-{spec.slug}"
        )
    )

    # 1. Summary (ELI5)
    meta_parts = [f"**Spec:** `{spec.id}` (`{kind_val}`)"]
    if is_promotion and spec.promote_from:
        meta_parts.append(f"**Promotion:** `{spec.promote_from}` -> `{spec.target_branch}`")
    else:
        meta_parts.append(f"**Target:** `{spec.target_branch}`")
        meta_parts.append(f"**Branch:** `{branch_name}`")
    if ctx is not None and ctx.head_sha:
        meta_parts.append(f"**Head:** `{ctx.head_sha[:8]}`")
    if ctx is not None and ctx.run_id:
        meta_parts.append(f"**Run:** `{ctx.run_id}`")

    eli5_prose = ""
    if (
        notes is not None
        and notes.eli5
        and _validate_generic_section("Summary (ELI5)", notes.eli5) is None
    ):
        eli5_prose = _sanitize_markdown_prose(notes.eli5, max_chars=600, single_line=True)
    elif is_promotion:
        member_count = len(member_rows) or len(merged_members)
        eli5_prose = (
            f"Promotes {member_count} merged Spec(s) from `{spec.promote_from}` "
            f"into `{spec.target_branch}` for **{spec.id}: {spec.title}**."
            if member_count > 0
            else (
                f"Promotes integration branch `{spec.promote_from}` into "
                f"`{spec.target_branch}` for **{spec.id}: {spec.title}**."
            )
        )
    else:
        goal_sentence = _first_sentence(spec_sections.get("Goal", ""))
        eli5_prose = goal_sentence or f"Implements **{spec.id}**: {spec.title}."

    summary_body = f"{eli5_prose}\n\n" + " · ".join(meta_parts)

    # 2. Problem & Why
    problem_parts: list[str] = []
    if notes is not None and notes.problem_and_why:
        sanitized_note_problem = _sanitize_markdown_prose(notes.problem_and_why, max_chars=1200)
        if (
            sanitized_note_problem
            and _validate_generic_section("Problem & Why", sanitized_note_problem) is None
        ):
            problem_parts.append(sanitized_note_problem)
    for key in ("Problem", "Why", "Goal"):
        sec_text = spec_sections.get(key, "")
        if sec_text:
            sanitized = _sanitize_markdown_prose(sec_text, max_chars=900)
            if (
                sanitized
                and _validate_generic_section("Problem & Why", sanitized) is None
                and sanitized not in problem_parts
            ):
                problem_parts.append(sanitized)
    if not problem_parts:
        if is_promotion:
            problem_parts.append(
                f"Consolidates verified changes from `{spec.promote_from}` into "
                f"`{spec.target_branch}` under Promotion Spec `{spec.id}` ({spec.title})."
            )
        else:
            problem_parts.append(
                f"Delivers `{spec.id}` ({spec.title}) targeting `{spec.target_branch}` "
                "according to the approved Spec contract."
            )
    problem_body = "\n\n".join(problem_parts[:2])

    # 3. What Changed (builder supports file-list trimming for byte budget)
    def _build_what_changed(
        file_limit: int,
        member_row_limit: int | None = None,
        *,
        include_highlights: bool = True,
    ) -> str:
        parts: list[str] = []
        if is_promotion:
            parts.append(
                _render_included_specs_table(
                    merged_members,
                    member_rows,
                    promote_from=spec.promote_from,
                    max_rows=member_row_limit,
                )
            )

        if include_highlights and notes is not None and notes.what_changed:
            bullets = "\n".join(f"- {item}" for item in notes.what_changed[:8])
            parts.append(f"### Highlights (Coding Agent Notes)\n\n{bullets}")

        if include_diff_summary:
            if diff_summary.total_files > 0:
                shown_files = diff_summary.files[:file_limit]
                omitted = max(0, diff_summary.total_files - len(shown_files))
                diff_lines = [
                    "### Control-Plane Diff Summary",
                    "",
                    (
                        f"Changed **{diff_summary.total_files}** file(s) "
                        f"(`+{diff_summary.total_added}` / `-{diff_summary.total_removed}` lines)."
                    ),
                    "",
                ]
                for fstat in shown_files:
                    if fstat.is_binary:
                        diff_lines.append(f"- `{fstat.path}` (binary)")
                    else:
                        diff_lines.append(
                            f"- `{fstat.path}` (`+{fstat.added}` / `-{fstat.removed}`)"
                        )
                if omitted > 0:
                    diff_lines.append(
                        f"- _... {omitted} additional file(s) omitted to stay "
                        "within PR report limits._"
                    )
                parts.append("\n".join(diff_lines))
            else:
                scope_text = (
                    ", ".join(f"`{p}`" for p in spec.allowed_paths[:8])
                    if spec.allowed_paths
                    else "repository worktree outside `protected_paths`"
                )
                parts.append(f"- Scoped to {scope_text} (diff statistics pending commit sync).")

        if not parts:
            parts.append(f"- Implements `{spec.id}`: {spec.title}.")
        return "\n\n".join(parts)

    # 4. Visual Proof
    if diff_summary.touches_ui:
        ui_files = [f.path for f in diff_summary.files if _is_ui_path(f.path)][:5]
        ui_list = ", ".join(f"`{p}`" for p in ui_files)
        visual_body = (
            f"UI/web files modified ({ui_list}). Attach fixture-only Before/After visual proof "
            "during human review (never real user data, paths, or tokens)."
        )
    else:
        visual_body = "N/A — no UI or web console files changed in this diff."

    # 5. Verification & Testing
    verify_body = _build_verification_section(spec, ctx, diff_summary, notes)

    # 6. Performance
    perf_body = "Performance impact has not been measured. Review hot paths before merging."
    for source in (notes.performance if notes else "", spec_sections.get("Performance", "")):
        performance = _sanitize_markdown_prose(source, max_chars=600)
        if performance and _validate_performance_content(performance) is None:
            perf_body = performance
            break

    # 7. Risk & Rollback
    risk_level, blast_points, rollback_text = derive_risk_assessment(spec, ctx, diff_summary)
    blast_joined = " ".join(blast_points)
    risk_lines = [
        f"**Level:** {risk_level}",
        "",
        f"- **Blast radius:** {blast_joined}",
        f"- **Rollback:** {rollback_text}",
    ]
    if notes is not None and notes.risk_notes:
        sanitized_risk = _sanitize_markdown_prose(notes.risk_notes, max_chars=800, single_line=True)
        if sanitized_risk and not _is_placeholder_text(sanitized_risk):
            risk_lines.append(f"- **Additional notes (coding agent):** {sanitized_risk}")
    risk_body = "\n".join(risk_lines)

    # 8. Review & Checklist
    review_body = _build_review_section(spec, ctx)

    def _assemble(
        summary_s: str,
        problem_s: str,
        changed_s: str,
        visual_s: str,
        verify_s: str,
        perf_s: str,
        risk_s: str,
        review_s: str,
    ) -> str:
        blocks = [
            ("Summary (ELI5)", summary_s),
            ("Problem & Why", problem_s),
            ("What Changed", changed_s),
            ("Visual Proof", visual_s),
            ("Verification & Testing", verify_s),
            ("Performance", perf_s),
            ("Risk & Rollback", risk_s),
            ("Review & Checklist", review_s),
        ]
        # Strip closed and lone HTML comment markers per section so no unclosed `<!--`
        # can ever span across sections or corrupt rendered Markdown.
        rendered = "\n\n".join(
            f"## {title}\n\n{_strip_html_comment_markers(content).strip()}"
            for title, content in blocks
        )
        return _scrub_pr_text(rendered.strip()) + "\n"

    # First try full detail; if over `max_body_bytes`, trim progressively while preserving
    # all 8 section headers and valid answers in every required section.
    candidate = _assemble(
        summary_body,
        problem_body,
        _build_what_changed(max_files),
        visual_body,
        verify_body,
        perf_body,
        risk_body,
        review_body,
    )
    if _utf8_len(candidate) <= max_body_bytes and validate_pr_body(candidate).ok:
        return candidate

    # Pass 1: progressively shrink changed-file list and promotion member table rows.
    for file_cap, member_cap in ((15, 30), (8, 15), (3, 8), (0, 5)):
        candidate = _assemble(
            summary_body,
            problem_body,
            _build_what_changed(file_cap, member_row_limit=member_cap),
            visual_body,
            verify_body,
            perf_body,
            risk_body,
            review_body,
        )
        if _utf8_len(candidate) <= max_body_bytes and validate_pr_body(candidate).ok:
            return candidate

    # Pass 2: trim all 8 sections (including Visual Proof) using budgets that sum strictly
    # below `max_body_bytes` minus fixed section-header overhead (~172 bytes), so Promotion
    # and rich single-Spec PRs stay within budget without falling through to `minimal_valid`.
    header_overhead = 220
    content_budget = max(512, max_body_bytes - header_overhead)
    compact_summary = _truncate_utf8_safe(summary_body, content_budget * 10 // 100)
    compact_problem = _truncate_utf8_safe(problem_body, content_budget * 12 // 100)
    compact_changed = _truncate_utf8_safe(
        _build_what_changed(0, member_row_limit=3, include_highlights=not is_promotion),
        content_budget * 24 // 100,
    )
    compact_visual = _truncate_utf8_safe(visual_body, content_budget * 6 // 100)
    compact_verify = _truncate_utf8_safe(verify_body, content_budget * 14 // 100)
    compact_perf = _truncate_utf8_safe(perf_body, content_budget * 10 // 100)
    compact_risk = _truncate_utf8_safe(risk_body, content_budget * 12 // 100)
    compact_review = _truncate_utf8_safe(review_body, content_budget * 12 // 100)

    candidate = _assemble(
        compact_summary,
        compact_problem,
        compact_changed,
        compact_visual,
        compact_verify,
        compact_perf,
        compact_risk,
        compact_review,
    )
    if _utf8_len(candidate) <= max_body_bytes and validate_pr_body(candidate).ok:
        return candidate

    # Absolute minimal fallback guaranteed to fit within `max_body_bytes` (>= 4 KiB)
    # and still pass `validate_pr_body` while preserving `### Included Specs (N)` for Promotions.
    if is_promotion:
        compact_promo_table = _truncate_utf8_safe(
            _render_included_specs_table(
                merged_members,
                member_rows,
                promote_from=spec.promote_from,
                max_rows=3,
            ),
            max(256, max_body_bytes // 3),
        )
        minimal_changed = (
            f"{compact_promo_table}\n\n"
            f"- Changed {diff_summary.total_files} file(s) "
            f"(`+{diff_summary.total_added}/-{diff_summary.total_removed}`)."
        )
    else:
        minimal_changed = (
            f"- Changed {diff_summary.total_files} file(s) "
            f"(`+{diff_summary.total_added}/-{diff_summary.total_removed}`)."
        )
    minimal_valid = _assemble(
        f"Implements `{spec.id}`: {spec.title[:120]}.",
        f"Delivers `{spec.id}` targeting `{spec.target_branch}` per Spec contract.",
        minimal_changed,
        "N/A — no visual changes listed in compacted body.",
        f"- Local verification: {ctx.verify_status if ctx else 'pending'}.",
        "Performance impact has not been measured.",
        (
            f"**Level:** {risk_level}\n\n"
            f"- **Blast radius:** Targets `{spec.target_branch}`.\n"
            f"- **Rollback:** {rollback_text}"
        ),
        f"- Review status: {ctx.review_status if ctx else 'pending'} (`0 Lessons injected`).",
    )
    if _utf8_len(minimal_valid) > max_body_bytes or not validate_pr_body(minimal_valid).ok:
        raise ValueError("Cannot render a valid PR report within the configured byte limit")
    return minimal_valid


def render_structured_pr_body(
    spec: SpecContract,
    *,
    ctx: PrReportContext | None = None,
    config: PrReportConfig | None = None,
) -> str:
    """Render an autonomous single-Spec PR body (structured by default, minimal opt-out)."""
    fmt = getattr(config, "format", "structured")
    if fmt == "minimal":
        return _scrub_pr_text(_render_minimal_single_pr_body(spec))
    return _render_report_sections(spec, ctx=ctx, config=config, is_promotion=False)


def render_promotion_pr_body_structured(
    spec: SpecContract,
    merged_members: Sequence[SpecContract],
    *,
    member_rows: Sequence[PromotionMemberRow] = (),
    ctx: PrReportContext | None = None,
    config: PrReportConfig | None = None,
) -> str:
    """Render a consolidated Promotion PR body with `Included Specs` table embedded."""
    fmt = getattr(config, "format", "structured")
    if fmt == "minimal":
        return _scrub_pr_text(_render_minimal_promotion_pr_body(spec, merged_members, member_rows))
    return _render_report_sections(
        spec,
        ctx=ctx,
        config=config,
        is_promotion=True,
        merged_members=merged_members,
        member_rows=member_rows,
    )


# ----------------------------------------------------------------------
# Standalone Zero-Install CI CLI Entrypoint
# ----------------------------------------------------------------------


def _write_step_summary(result: PrBodyValidationResult) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    lines = ["### PR Description Section Check", ""]
    if result.ok:
        checked = ", ".join(f"`{sec}`" for sec in result.checked_sections)
        lines.append(f"Passed: required sections ({checked}) are present and substantive.")
    else:
        lines.append("Failed: please complete the required Pull Request description sections:")
        lines.append("")
        for err in result.errors:
            lines.append(f"- {err}")
    lines.append("")
    try:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines))
    except OSError:
        pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `python3 forgecruise/pr_report.py --check`."""
    parser = argparse.ArgumentParser(
        description="Validate required sections in a Pull Request Markdown description."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate PR body from --file, PR_BODY env var, or stdin.",
    )
    parser.add_argument(
        "--file",
        type=Path,
        default=None,
        help="Optional path to a Markdown file containing the PR body.",
    )
    parser.add_argument(
        "--required-section",
        action="append",
        dest="required_sections",
        default=None,
        help="Override required section heading(s) (repeatable).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not args.check:
        parser.print_help()
        return 2

    try:
        if args.file is not None:
            with args.file.open(encoding="utf-8") as stream:
                body = stream.read(DEFAULT_MAX_BODY_LENGTH + 1)
        elif "PR_BODY" in os.environ:
            body = os.environ["PR_BODY"]
        else:
            body = sys.stdin.read(DEFAULT_MAX_BODY_LENGTH + 1)
    except (OSError, UnicodeError) as exc:
        print(f"Cannot read PR description: {exc}", file=sys.stderr)
        return 2

    required = (
        tuple(args.required_sections) if args.required_sections else DEFAULT_REQUIRED_SECTIONS
    )
    result = validate_pr_body(body, required_sections=required)
    _write_step_summary(result)

    if result.ok:
        checked = ", ".join(result.checked_sections)
        print(f"PR description check passed ({checked}).")
        return 0

    for err in result.errors:
        print(f"::error title=PR Description Check::{err}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
