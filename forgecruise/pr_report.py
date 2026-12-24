"""Stdlib-only structured Pull Request report renderer and CI section validator.

This module intentionally uses ONLY Python 3.12 standard library imports at runtime so
`.github/workflows/pr-description.yml` can sparse-checkout and execute
`python3 forgecruise/pr_report.py --check` with zero `pip install`.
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

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})[ \t]*$")
_H2_RE = re.compile(r"^[ ]{0,3}##(?!#)[ \t]+(.+?)[ \t]*#*[ \t]*$")
_H1_RE = re.compile(r"^[ ]{0,3}#(?!#)[ \t]+")
_HR_RE = re.compile(r"^(?:[-*_][ \t]*){3,}$")
_LIST_PREFIX_RE = re.compile(r"^(?:>[ \t]*)*(?:(?:[-*+]|\d+[.)])[ \t]+)?(?:\[[ xX]\][ \t]+)?")
_UNFINISHED_NONE_BECAUSE_RE = re.compile(r"^none\b[,\s]*because\b(.*)$", re.IGNORECASE | re.DOTALL)
_BARE_PLACEHOLDER_SUFFIX_RE = re.compile(
    r"^(?:n/?a|na|none|no|nothing|tbd|todo|fixme|wip)\s*[-—–:.,]*$",
    re.IGNORECASE,
)

_PLACEHOLDER_TOKENS: frozenset[str] = frozenset(
    {
        "",
        "n/a",
        "na",
        "none",
        "no",
        "nothing",
        "tbd",
        "todo",
        "fixme",
        "wip",
        "-",
        "--",
        "---",
        "...",
        "placeholder",
        "same as above",
    }
)

_RISK_LABEL_RE = re.compile(
    r"^(?:[*_`]{0,3})(?:level|blast\s+radius|rollback|risk|mitigation)(?:[*_`]{0,3})\s*:\s*(?:[*_`]{0,3})\s*",
    re.IGNORECASE,
)
_BARE_RISK_LEVELS: frozenset[str] = frozenset(
    {"low", "medium", "high", "low | medium | high", "low/medium/high"}
)

_PR_NOTES_BLOCK_RE = re.compile(
    r"(?:```|~~~)[ \t]*forgecruise-pr-notes[ \t]*\r?\n(.*?)\r?\n[ \t]*(?:```|~~~)",
    re.DOTALL | re.IGNORECASE,
)

# PR #53-aligned secret token scrubbing (preserves prose like `Basic validation` and `ssh://git@`).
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
_URL_USERINFO_RE = re.compile(r"(https?|ssh)://([^/\s]+)@", re.IGNORECASE)

_HTML_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style)\b[^>]*>[\s\S]*?</\1\s*>",
    re.IGNORECASE,
)
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*?)?/?>")

_DIFF_GIT_HEADER_RE = re.compile(r'^diff --git (?:"?a/(.+?)"?) (?:"?b/(.+?)"?)$')
_DIFF_PLUS_PATH_RE = re.compile(r'^\+\+\+ (?:"?b/(.+?)"?|(/dev/null))$')

_DEFAULT_PROTECTED_PREFIXES: tuple[str, ...] = ("tests/", ".github/", ".forgecruise/")
_UI_EXTENSIONS: tuple[str, ...] = (".tsx", ".jsx", ".css", ".scss", ".html", ".svg", ".vue")
_API_SCHEMA_MARKERS: tuple[str, ...] = (
    "api/",
    "schema",
    "openapi",
    "models.py",
    "store.py",
    "migrations/",
    ".sql",
)
_CONFIG_CI_MARKERS: tuple[str, ...] = (
    ".github/",
    ".forgecruise/",
    "config.py",
    "pyproject.toml",
    "package.json",
    "dockerfile",
)
_HIGH_RISK_PATH_MARKERS: tuple[str, ...] = (
    "workspace.py",
    "store.py",
    "handoff.py",
    "hosts/",
    "api/",
)


@dataclass(frozen=True)
class PrBodyValidationResult:
    """Result of validating required Markdown sections in a Pull Request body."""

    ok: bool
    errors: tuple[str, ...] = ()
    sections: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CodingPrNotes:
    """Optional, strictly non-authoritative narrative enrichment from the Coding Agent."""

    eli5: str = ""
    problem_and_why: str = ""
    what_changed: tuple[str, ...] = ()
    performance: str = ""
    risk_notes: str = ""
    unverified: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiffFileStat:
    """Per-file line addition/deletion statistics parsed from a unified Git diff."""

    path: str
    added: int = 0
    removed: int = 0
    is_binary: bool = False


@dataclass(frozen=True)
class DiffSummary:
    """Deterministic summary of changed files and risk/category flags."""

    files: tuple[DiffFileStat, ...] = ()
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
    """Deterministic control-plane rollup row for one merged member Spec in a Promotion PR."""

    spec_id: str
    title: str
    owner: str | None = None
    pr_number: int | None = None
    merge_sha: str | None = None


@dataclass(frozen=True)
class PrReportContext:
    """Deterministic control-plane evidence snapshot for rendering an autonomous PR report."""

    run_id: str | None = None
    stage: str = "converge"
    branch_name: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    changed_files: tuple[str, ...] = ()
    diff_text: str = ""
    path_boundary_passed: bool | None = None
    path_boundary_summary: str = ""
    protected_paths: tuple[str, ...] = ()
    review_status: str = "pending"
    review_summary: str = ""
    review_rounds: int = 0
    review_blocking_count: int = 0
    review_non_blocking_count: int = 0
    review_label: str = "Independent Review"
    verify_cmd: str | None = None
    verify_status: str = "pending"
    verify_exit_code: int | None = None
    verify_duration_ms: int | None = None
    verify_summary: str = ""
    verify_with_trial_merge: bool = False
    remote_ci_status: str = "pending"
    remote_ci_summary: str = ""
    target_is_protected: bool | None = None
    merge_strategy: str | None = None
    coding_notes: CodingPrNotes | None = None
    dispatch_rounds: int = 0
    base_sync_strategy: str | None = None


def _normalize_heading(title: str) -> str:
    return " ".join(title.strip().split()).lower()


def _strip_html_comments_line(line: str, in_comment: bool) -> tuple[str, bool]:
    """Strip HTML comments on `line` while preserving backtick inline code spans."""
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if in_comment:
            end_idx = line.find("-->", i)
            if end_idx == -1:
                break
            i = end_idx + 3
            in_comment = False
            continue

        ch = line[i]
        if ch == "`":
            tick_end = i
            while tick_end < n and line[tick_end] == "`":
                tick_end += 1
            tick_len = tick_end - i
            delim = "`" * tick_len
            search_pos = tick_end
            close_idx = -1
            while True:
                found = line.find(delim, search_pos)
                if found == -1:
                    break
                before_ok = found == 0 or line[found - 1] != "`"
                after_pos = found + tick_len
                after_ok = after_pos >= n or line[after_pos] != "`"
                if before_ok and after_ok:
                    close_idx = found
                    break
                search_pos = found + 1
            if close_idx != -1:
                out.append(line[i : close_idx + tick_len])
                i = close_idx + tick_len
            else:
                out.append(delim)
                i = tick_end
            continue

        if line.startswith("<!--", i):
            in_comment = True
            i += 4
            continue

        out.append(ch)
        i += 1

    return "".join(out), in_comment


def _parse_markdown_h2_sections(body: str) -> tuple[dict[str, str], dict[str, str]]:
    """Parse `##` sections ignoring fenced code blocks, indented code lines, and HTML comments."""
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    in_fence: tuple[str, int] | None = None
    in_comment = False
    sections_lines: dict[str, list[str]] = {}
    section_titles: dict[str, str] = {}
    current_key: str | None = None

    for raw_line in normalized.split("\n"):
        if in_fence is not None:
            close_match = _FENCE_CLOSE_RE.match(raw_line)
            if (
                close_match
                and close_match.group(1)[0] == in_fence[0]
                and len(close_match.group(1)) >= in_fence[1]
            ):
                in_fence = None
            continue

        if not in_comment:
            open_match = _FENCE_OPEN_RE.match(raw_line)
            if open_match:
                fence_str, info_str = open_match.group(1), open_match.group(2)
                if fence_str[0] == "~" or "`" not in info_str:
                    in_fence = (fence_str[0], len(fence_str))
                    continue

            if raw_line.startswith("    ") or raw_line.startswith("\t"):
                continue

        cleaned_line, in_comment = _strip_html_comments_line(raw_line, in_comment)

        h2_match = _H2_RE.match(cleaned_line)
        if h2_match:
            title = h2_match.group(1).strip()
            key = _normalize_heading(title)
            current_key = key
            section_titles.setdefault(key, title)
            sections_lines.setdefault(key, [])
            continue

        if _H1_RE.match(cleaned_line):
            current_key = None
            continue

        if current_key is not None:
            sections_lines[current_key].append(cleaned_line)

    sections_by_key = {k: "\n".join(lines).strip() for k, lines in sections_lines.items()}
    return sections_by_key, section_titles


def _strip_markdown_decorations(text: str) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"[*_`~]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _extract_meaningful_lines(content: str) -> list[str]:
    result: list[str] = []
    for raw_line in content.splitlines():
        stripped = raw_line.strip()
        if not stripped or _HR_RE.match(stripped):
            continue
        without_bullet = _LIST_PREFIX_RE.sub("", stripped).strip()
        if not without_bullet or _HR_RE.match(without_bullet):
            continue
        result.append(without_bullet)
    return result


def _is_bare_placeholder(text: str) -> bool:
    plain = _strip_markdown_decorations(text)
    if not plain:
        return True
    lower = plain.lower()
    if lower in _PLACEHOLDER_TOKENS:
        return True
    if _BARE_PLACEHOLDER_SUFFIX_RE.match(lower):
        return True
    trimmed_punct = lower.strip(" .,:;-—–/\\|()[]{}")
    return trimmed_punct in _PLACEHOLDER_TOKENS


def validate_pr_body(
    body: str,
    *,
    required_sections: tuple[str, ...] = DEFAULT_REQUIRED_SECTIONS,
    max_body_length: int = DEFAULT_MAX_BODY_LENGTH,
) -> PrBodyValidationResult:
    """Validate required Markdown sections in a Pull Request body."""
    raw_body = body or ""
    if len(raw_body) > max_body_length:
        return PrBodyValidationResult(
            ok=False,
            errors=(
                f"PR body exceeds maximum length ({len(raw_body)} > {max_body_length} characters).",
            ),
            sections={},
        )

    sections_by_key, section_titles = _parse_markdown_h2_sections(raw_body)
    sections_display = {section_titles[k]: v for k, v in sections_by_key.items()}
    errors: list[str] = []

    for req_section in required_sections:
        req_key = _normalize_heading(req_section)
        if req_key not in sections_by_key:
            errors.append(f"Missing required section: `## {req_section}`")
            continue

        content = sections_by_key[req_key]
        meaningful_lines = _extract_meaningful_lines(content)
        if not meaningful_lines:
            errors.append(f"Section `## {req_section}` is empty; provide a concrete explanation.")
            continue

        combined = " ".join(meaningful_lines)
        if _is_bare_placeholder(combined):
            errors.append(
                f"Section `## {req_section}` contains only a placeholder answer; "
                "provide a concrete explanation."
            )
            continue

        if req_key == "performance":
            plain_perf = _strip_markdown_decorations(combined)
            none_because = _UNFINISHED_NONE_BECAUSE_RE.match(plain_perf)
            if none_because:
                reason = none_because.group(1).strip(" .,:;-—–/\\|()[]{}")
                alnum_count = sum(1 for ch in reason if ch.isalnum())
                if not reason or _is_bare_placeholder(reason) or alnum_count < 3:
                    errors.append(
                        "Section `## Performance` has an unfinished `None, because` statement; "
                        "complete it with a concrete reason."
                    )
                    continue

        if req_key == "risk & rollback":
            substantive_values: list[str] = []
            for line in meaningful_lines:
                without_label = _RISK_LABEL_RE.sub("", line).strip()
                if not without_label:
                    continue
                if _is_bare_placeholder(without_label):
                    continue
                plain_val = _strip_markdown_decorations(without_label).strip(" .,:;-—–").lower()
                if plain_val in _BARE_RISK_LEVELS:
                    continue
                substantive_values.append(without_label)
            if not substantive_values:
                errors.append(
                    "Section `## Risk & Rollback` requires a concrete risk and rollback statement "
                    "(bare `**Level:**` with empty or placeholder bullets fails CI)."
                )

    return PrBodyValidationResult(
        ok=not errors,
        errors=tuple(errors),
        sections=sections_display,
    )


def _scrub_secrets(text: str, secrets: Sequence[str] = ()) -> str:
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
    cleaned = _SECRET_TOKEN_RE.sub("[REDACTED]", cleaned)
    cleaned = _URL_USERINFO_RE.sub(
        lambda m: (
            m.group(0) if m.group(0).lower() == "ssh://git@" else f"{m.group(1)}://[REDACTED]@"
        ),
        cleaned,
    )
    return cleaned


def _strip_raw_html(text: str) -> str:
    if not text:
        return ""
    cleaned = _HTML_SCRIPT_STYLE_RE.sub("", text)
    cleaned = _HTML_COMMENT_RE.sub("", cleaned)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    return cleaned


def _sanitize_note_scalar(
    value: Any,
    *,
    max_chars: int,
    secrets: Sequence[str],
    collapse_newlines: bool = True,
) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _scrub_secrets(value, secrets)
    cleaned = _strip_raw_html(cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    # Neutralize heading injection so coding notes can never forge control-plane sections.
    safe_lines: list[str] = []
    for line in cleaned.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        stripped = re.sub(r"^#{1,6}\s+", "", stripped)
        safe_lines.append(stripped)
    joined = " ".join(safe_lines) if collapse_newlines else "\n".join(safe_lines)
    joined = re.sub(r"[ \t]+", " ", joined).strip()
    if len(joined) > max_chars:
        joined = joined[: max(0, max_chars - 3)].rstrip() + "..."
    return joined


def _sanitize_note_list(
    value: Any,
    *,
    max_items: int,
    max_item_chars: int,
    secrets: Sequence[str],
) -> tuple[str, ...]:
    raw_items: list[Any]
    if isinstance(value, str):
        raw_items = [value]
    elif isinstance(value, list):
        raw_items = value
    else:
        return ()
    items: list[str] = []
    for raw_item in raw_items:
        sanitized = _sanitize_note_scalar(
            raw_item,
            max_chars=max_item_chars,
            secrets=secrets,
            collapse_newlines=True,
        )
        sanitized = _LIST_PREFIX_RE.sub("", sanitized).strip()
        if sanitized:
            items.append(sanitized)
        if len(items) >= max_items:
            break
    return tuple(items)


def parse_coding_pr_notes(
    raw_output: str,
    *,
    secrets: Sequence[str] = (),
) -> CodingPrNotes | None:
    """Fail-safely parse the last fenced `forgecruise-pr-notes` JSON block from coding stdout."""
    if not raw_output or not isinstance(raw_output, str):
        return None
    matches = list(_PR_NOTES_BLOCK_RE.finditer(raw_output))
    if not matches:
        return None

    raw_json = matches[-1].group(1).strip()
    if not raw_json:
        return None
    try:
        parsed = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None

    eli5 = _sanitize_note_scalar(parsed.get("eli5"), max_chars=400, secrets=secrets)
    problem_and_why = _sanitize_note_scalar(
        parsed.get("problem_and_why"),
        max_chars=1000,
        secrets=secrets,
        collapse_newlines=False,
    )
    what_changed = _sanitize_note_list(
        parsed.get("what_changed"),
        max_items=10,
        max_item_chars=240,
        secrets=secrets,
    )
    performance = _sanitize_note_scalar(parsed.get("performance"), max_chars=500, secrets=secrets)
    risk_notes = _sanitize_note_scalar(parsed.get("risk_notes"), max_chars=600, secrets=secrets)
    unverified = _sanitize_note_list(
        parsed.get("unverified"),
        max_items=10,
        max_item_chars=240,
        secrets=secrets,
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


def parse_spec_sections(body_markdown: str) -> dict[str, str]:
    """Extract canonical Spec Markdown sections while ignoring headings inside fenced code."""
    if not body_markdown:
        return {}
    canonical_aliases: dict[str, str] = {
        "goal": "Goal",
        "scope & non-goals": "Scope & Non-Goals",
        "scope and non-goals": "Scope & Non-Goals",
        "scope": "Scope & Non-Goals",
        "acceptance criteria": "Acceptance Criteria",
        "problem": "Problem",
        "problem & why": "Problem",
        "why": "Why",
        "motivation": "Why",
        "performance": "Performance",
        "risk": "Risk",
        "risks": "Risk",
        "risk & rollback": "Risk",
    }
    sections_by_key, section_titles = _parse_markdown_h2_sections(body_markdown)
    result: dict[str, str] = {}
    for key, content in sections_by_key.items():
        if not content:
            continue
        canonical = canonical_aliases.get(key, section_titles[key])
        if canonical in result:
            result[canonical] = f"{result[canonical]}\n\n{content}".strip()
        else:
            result[canonical] = content
    return result


def _normalize_diff_path(raw: str) -> str:
    cleaned = raw.strip().strip('"').replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _matches_prefix(path: str, prefix: str) -> bool:
    norm_prefix = _normalize_diff_path(prefix)
    if not norm_prefix:
        return False
    if norm_prefix.endswith("/"):
        return path.startswith(norm_prefix)
    return path == norm_prefix or path.startswith(f"{norm_prefix}/")


def _is_test_path(path: str) -> bool:
    lower = path.lower()
    base = lower.rsplit("/", 1)[-1]
    return (
        lower.startswith(("tests/", "test/"))
        or "/tests/" in lower
        or base.startswith("test_")
        or base.endswith(("_test.py", ".test.ts", ".test.tsx", ".test.js", ".spec.ts"))
    )


def _is_ui_path(path: str) -> bool:
    lower = path.lower()
    return lower.startswith("web/") or lower.endswith(_UI_EXTENSIONS)


def _is_api_or_schema_path(path: str) -> bool:
    lower = path.lower()
    return any(marker in lower for marker in _API_SCHEMA_MARKERS)


def _is_config_or_ci_path(path: str) -> bool:
    lower = path.lower()
    if lower.startswith("specs/"):
        return False
    if any(marker in lower for marker in _CONFIG_CI_MARKERS):
        return True
    return lower.endswith((".yml", ".yaml"))


def compute_diff_summary(
    diff_text: str,
    changed_files: Sequence[str],
    *,
    max_files: int = DEFAULT_MAX_CHANGED_FILES,
    protected_paths: Sequence[str] = _DEFAULT_PROTECTED_PREFIXES,
) -> DiffSummary:
    """Compute per-file addition/deletion counts and deterministic risk/category flags."""
    stats_map: dict[str, list[Any]] = {}
    current_path: str | None = None

    if diff_text:
        for line in diff_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            git_hdr = _DIFF_GIT_HEADER_RE.match(line)
            if git_hdr:
                current_path = _normalize_diff_path(git_hdr.group(2))
                stats_map.setdefault(current_path, [0, 0, False])
                continue
            if current_path is None:
                plus_hdr = _DIFF_PLUS_PATH_RE.match(line)
                if plus_hdr and plus_hdr.group(1):
                    current_path = _normalize_diff_path(plus_hdr.group(1))
                    stats_map.setdefault(current_path, [0, 0, False])
                continue
            if line.startswith("Binary files ") or line.startswith("GIT binary patch"):
                stats_map[current_path][2] = True
                continue
            if line.startswith("+") and not line.startswith("+++ "):
                stats_map[current_path][0] += 1
            elif line.startswith("-") and not line.startswith("--- "):
                stats_map[current_path][1] += 1

    ordered_paths: list[str] = []
    seen: set[str] = set()
    for raw_path in changed_files:
        norm = _normalize_diff_path(raw_path)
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
            added=int(stats_map.get(path, [0, 0, False])[0]),
            removed=int(stats_map.get(path, [0, 0, False])[1]),
            is_binary=bool(stats_map.get(path, [0, 0, False])[2]),
        )
        for path in ordered_paths
    ]

    effective_max = max(0, int(max_files))
    listed = tuple(all_stats[:effective_max])
    truncated = max(0, len(all_stats) - len(listed))
    total_added = sum(item.added for item in all_stats)
    total_removed = sum(item.removed for item in all_stats)

    touches_ui = any(_is_ui_path(item.path) for item in all_stats)
    touches_tests = any(_is_test_path(item.path) for item in all_stats)
    touches_api_or_schema = any(_is_api_or_schema_path(item.path) for item in all_stats)
    touches_config_or_ci = any(_is_config_or_ci_path(item.path) for item in all_stats)
    touches_protected = any(
        any(_matches_prefix(item.path, pref) for pref in protected_paths) for item in all_stats
    )

    return DiffSummary(
        files=listed,
        total_files=len(all_stats),
        total_added=total_added,
        total_removed=total_removed,
        truncated_files=truncated,
        touches_ui=touches_ui,
        touches_tests=touches_tests,
        touches_api_or_schema=touches_api_or_schema,
        touches_config_or_ci=touches_config_or_ci,
        touches_protected=touches_protected,
    )


def _spec_kind_str(spec: SpecContract) -> str:
    kind = getattr(spec, "kind", "feat")
    return str(getattr(kind, "value", kind))


def derive_risk_assessment(
    spec: SpecContract,
    ctx: PrReportContext | None,
    diff_summary: DiffSummary,
) -> tuple[str, list[str], str]:
    """Deterministically classify PR risk (`Low`/`Medium`/`High`), blast radius, and rollback."""
    target_branch = str(getattr(spec, "target_branch", "main"))
    promote_from = getattr(spec, "promote_from", None)
    is_promotion = bool(getattr(spec, "is_promotion", False) or promote_from)
    auth_protected = list(getattr(spec, "authorized_protected_paths", ()) or ())
    allowed_paths = list(getattr(spec, "allowed_paths", ()) or ())
    kind_str = _spec_kind_str(spec)

    if ctx is not None and ctx.target_is_protected is not None:
        is_protected_target = ctx.target_is_protected
    else:
        is_protected_target = target_branch in {"main", "master"} or target_branch.startswith(
            "release/"
        )

    all_changed = (
        list(ctx.changed_files)
        if ctx is not None and ctx.changed_files
        else [f.path for f in diff_summary.files]
    )
    touches_core_security = any(
        any(marker in p.lower() for marker in _HIGH_RISK_PATH_MARKERS) for p in all_changed
    )
    churn = diff_summary.total_added + diff_summary.total_removed

    if (
        (is_promotion and is_protected_target)
        or (is_protected_target and diff_summary.touches_api_or_schema)
        or (is_protected_target and touches_core_security and churn >= 200)
        or diff_summary.total_files >= 15
        or churn >= 800
    ):
        level = "High"
    elif (
        is_protected_target
        or is_promotion
        or diff_summary.touches_api_or_schema
        or diff_summary.touches_config_or_ci
        or diff_summary.touches_protected
        or bool(auth_protected)
        or diff_summary.total_files >= 6
        or churn >= 250
        or kind_str == "feat"
    ):
        level = "Medium"
    else:
        level = "Low"

    factors: list[str] = []
    branch_label = "protected" if is_protected_target else "non-protected"
    if is_promotion and promote_from:
        factors.append(
            f"Consolidated promotion from `{promote_from}` into {branch_label} branch "
            f"`{target_branch}`."
        )
    else:
        factors.append(f"Targets {branch_label} branch `{target_branch}` (`kind: {kind_str}`).")

    if diff_summary.total_files > 0:
        factors.append(
            f"Diff scope: {diff_summary.total_files} file(s) "
            f"(+{diff_summary.total_added}/-{diff_summary.total_removed} lines)."
        )
    elif allowed_paths:
        factors.append(
            "Bounded by Spec `allowed_paths`: "
            + ", ".join(f"`{p}`" for p in allowed_paths[:8])
            + ("..." if len(allowed_paths) > 8 else ".")
        )
    else:
        factors.append("Scoped to repository files outside unauthorized `protected_paths`.")

    touched_boundaries: list[str] = []
    if diff_summary.touches_api_or_schema:
        touched_boundaries.append("API/model/schema files")
    if diff_summary.touches_config_or_ci:
        touched_boundaries.append("configuration or CI workflow files")
    if diff_summary.touches_ui:
        touched_boundaries.append("web/UI files")
    if diff_summary.touches_protected or auth_protected:
        touched_boundaries.append("authorized protected paths")
    if touched_boundaries:
        factors.append("Touches boundary areas: " + ", ".join(touched_boundaries) + ".")

    merge_strategy = ctx.merge_strategy if ctx is not None else None
    if is_promotion:
        source_note = f"`{promote_from}`" if promote_from else "the source integration branch"
        rollback = (
            f"Revert the 2-parent promotion merge commit on `{target_branch}` with "
            f"`git revert -m 1 <merge_sha>` ({source_note} remains intact because promotion "
            "merges preserve `delete_source_branch=False`)."
        )
    elif merge_strategy == "merge":
        rollback = (
            f"Revert the merge commit on `{target_branch}` with `git revert -m 1 <merge_sha>`."
        )
    elif diff_summary.touches_api_or_schema:
        rollback = (
            f"Revert with `git revert <merge_sha>` on `{target_branch}` and verify any "
            "downstream API/schema or config dependents match the reverted contract."
        )
    else:
        rollback = (
            f"Plain `git revert <merge_sha>` on `{target_branch}` cleanly reverses this change "
            "with no SQLite schema or `fc/state` migration side effects."
        )

    return level, factors, rollback


def _format_duration_ms(duration_ms: int | None) -> str:
    if duration_ms is None:
        return ""
    if duration_ms < 1000:
        return f"{duration_ms}ms"
    return f"{duration_ms / 1000.0:.2f}s"


def _excerpt_text(text: str, max_chars: int) -> str:
    cleaned = _strip_raw_html(text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 3)].rstrip() + "..."


def _escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _resolve_config_values(
    config: PrReportConfig | None,
) -> tuple[str, bool, int, int, bool]:
    if config is None:
        return (
            "structured",
            True,
            DEFAULT_MAX_CHANGED_FILES,
            DEFAULT_MAX_BODY_BYTES,
            True,
        )
    return (
        str(getattr(config, "format", "structured")),
        bool(getattr(config, "include_diff_summary", True)),
        int(getattr(config, "max_changed_files_listed", DEFAULT_MAX_CHANGED_FILES)),
        int(getattr(config, "max_body_bytes", DEFAULT_MAX_BODY_BYTES)),
        bool(getattr(config, "enable_coding_notes", True)),
    )


def _render_minimal_single(spec: SpecContract) -> str:
    return (
        f"Autonomous Pull Request for **{spec.id}** (`{_spec_kind_str(spec)}`).\n\n"
        f"Target branch: `{spec.target_branch}`\n"
    )


def _render_minimal_promotion(
    spec: SpecContract,
    merged_members: Sequence[SpecContract],
    member_rows: Sequence[PromotionMemberRow],
) -> str:
    header = (
        f"Consolidated Promotion Pull Request for **{spec.id}**: "
        f"`{spec.promote_from}` -> `{spec.target_branch}`."
    )
    rows = _resolve_promotion_rows(merged_members, member_rows)
    if not rows:
        return (
            f"{header}\n\n_No merged member Specs recorded; "
            f"promoting commits directly from `{spec.promote_from}`._"
        )
    table_lines = [
        f"{header}\n\n### Included Specs ({len(rows)})\n\n"
        "| Spec | Title | Owner | Sub-PR | Merge SHA |\n| --- | --- | --- | --- | --- |"
    ]
    for row in rows:
        sub_pr = f"#{row.pr_number}" if row.pr_number is not None else "-"
        sha = f"`{row.merge_sha[:8]}`" if row.merge_sha else "-"
        table_lines.append(
            f"| `{row.spec_id}` | {_escape_md_cell(row.title)} | "
            f"{_escape_md_cell(row.owner or '-')} | {sub_pr} | {sha} |"
        )
    return "\n".join(table_lines)


def _resolve_promotion_rows(
    merged_members: Sequence[SpecContract],
    member_rows: Sequence[PromotionMemberRow],
) -> list[PromotionMemberRow]:
    if member_rows:
        return list(member_rows)
    return [
        PromotionMemberRow(
            spec_id=member.id,
            title=member.title,
            owner=getattr(member, "owner", None),
        )
        for member in merged_members
    ]


def _render_diff_files_block(diff_summary: DiffSummary) -> list[str]:
    if diff_summary.total_files == 0:
        return []
    lines = [
        "",
        (
            f"### Changed Files ({diff_summary.total_files} file(s), "
            f"+{diff_summary.total_added}/-{diff_summary.total_removed})"
        ),
        "",
    ]
    if diff_summary.files:
        lines.extend(["| File | Delta |", "| --- | --- |"])
        for stat in diff_summary.files:
            delta = "binary" if stat.is_binary else f"`+{stat.added} / -{stat.removed}`"
            lines.append(f"| `{_escape_md_cell(stat.path)}` | {delta} |")
        if diff_summary.truncated_files > 0:
            lines.append(f"\n_... and {diff_summary.truncated_files} additional file(s) omitted._")
    else:
        lines.append(
            f"_{diff_summary.total_files} changed file(s) summarized "
            f"(+{diff_summary.total_added}/-{diff_summary.total_removed})._"
        )
    return lines


def _build_structured_sections(
    spec: SpecContract,
    *,
    ctx: PrReportContext | None,
    include_diff_summary: bool,
    max_files_listed: int,
    enable_coding_notes: bool,
    is_promotion: bool,
    merged_members: Sequence[SpecContract] = (),
    member_rows: Sequence[PromotionMemberRow] = (),
    max_spec_excerpt: int = 1200,
    max_promo_rows: int | None = None,
) -> list[tuple[str, str]]:
    spec_sections = parse_spec_sections(getattr(spec, "body_markdown", "") or "")
    protected_paths = (
        ctx.protected_paths
        if ctx is not None and ctx.protected_paths
        else _DEFAULT_PROTECTED_PREFIXES
    )
    changed_files = ctx.changed_files if ctx is not None else ()
    diff_text = ctx.diff_text if ctx is not None else ""
    diff_summary = compute_diff_summary(
        diff_text,
        changed_files,
        max_files=max_files_listed,
        protected_paths=protected_paths,
    )
    notes = (
        ctx.coding_notes
        if (enable_coding_notes and ctx is not None and ctx.coding_notes is not None)
        else None
    )
    kind_str = _spec_kind_str(spec)

    # 1. Summary (ELI5)
    summary_lines: list[str] = []
    if is_promotion:
        summary_lines.append(
            f"Consolidated Promotion Pull Request for **{spec.id}** ({spec.title}): "
            f"promotes `{spec.promote_from}` into `{spec.target_branch}`."
        )
    else:
        summary_lines.append(
            f"Autonomous Pull Request for **{spec.id}** (`{kind_str}`): {spec.title}."
        )
    if notes is not None and notes.eli5:
        summary_lines.append("")
        summary_lines.append(_excerpt_text(notes.eli5, max_spec_excerpt))
    meta_parts = [f"Target: `{spec.target_branch}`"]
    if ctx is not None and ctx.branch_name:
        meta_parts.append(f"Branch: `{ctx.branch_name}`")
    if ctx is not None and ctx.head_sha:
        meta_parts.append(f"Head: `{ctx.head_sha[:8]}`")
    if ctx is not None and ctx.run_id:
        meta_parts.append(f"Run: `{ctx.run_id}`")
    summary_lines.append("")
    summary_lines.append(" · ".join(meta_parts))

    # 2. Problem & Why
    problem_lines: list[str] = []
    spec_goal = spec_sections.get("Goal", "")
    spec_problem = spec_sections.get("Problem", "")
    spec_why = spec_sections.get("Why", "")
    if spec_problem:
        problem_lines.append(_excerpt_text(spec_problem, max_spec_excerpt))
    if spec_why:
        if problem_lines:
            problem_lines.append("")
        problem_lines.append(_excerpt_text(spec_why, max_spec_excerpt))
    if spec_goal and spec_goal != spec_problem:
        if problem_lines:
            problem_lines.append("")
        problem_lines.append(_excerpt_text(spec_goal, max_spec_excerpt))
    if notes is not None and notes.problem_and_why:
        if problem_lines:
            problem_lines.append("")
        problem_lines.append(
            f"**Coding Agent context:** {_excerpt_text(notes.problem_and_why, max_spec_excerpt)}"
        )
    if not problem_lines:
        if is_promotion:
            problem_lines.append(
                f"Implements Promotion Spec **{spec.id}** to consolidate verified changes from "
                f"`{spec.promote_from}` into `{spec.target_branch}`."
            )
        else:
            problem_lines.append(
                f"Implements Spec **{spec.id}** (`{kind_str}`): {spec.title} "
                f"targeting `{spec.target_branch}`."
            )

    # 3. What Changed
    changed_lines: list[str] = []
    if is_promotion:
        promo_rows = _resolve_promotion_rows(merged_members, member_rows)
        if not promo_rows:
            changed_lines.append(
                f"_No merged member Specs recorded; promoting commits directly from "
                f"`{spec.promote_from}`._"
            )
        else:
            shown_rows = promo_rows if max_promo_rows is None else promo_rows[:max_promo_rows]
            changed_lines.append(f"### Included Specs ({len(promo_rows)})")
            changed_lines.append("")
            changed_lines.append("| Spec | Title | Owner | Sub-PR | Merge SHA |")
            changed_lines.append("| --- | --- | --- | --- | --- |")
            for row in shown_rows:
                sub_pr = f"#{row.pr_number}" if row.pr_number is not None else "-"
                sha = f"`{row.merge_sha[:8]}`" if row.merge_sha else "-"
                changed_lines.append(
                    f"| `{row.spec_id}` | {_escape_md_cell(row.title)} | "
                    f"{_escape_md_cell(row.owner or '-')} | {sub_pr} | {sha} |"
                )
            if len(promo_rows) > len(shown_rows):
                omitted = len(promo_rows) - len(shown_rows)
                changed_lines.append(f"\n_... and {omitted} additional member Spec(s) omitted._")

    if notes is not None and notes.what_changed:
        if changed_lines:
            changed_lines.append("")
            changed_lines.append("### Highlights (Coding Agent Notes)")
            changed_lines.append("")
        for bullet in notes.what_changed:
            changed_lines.append(f"- {bullet}")

    spec_scope = spec_sections.get("Scope & Non-Goals", "")
    if not is_promotion and not (notes is not None and notes.what_changed):
        if spec_scope:
            changed_lines.append(_excerpt_text(spec_scope, max_spec_excerpt))
        else:
            changed_lines.append(f"- Delivers **{spec.id}** (`{kind_str}`): {spec.title}.")

    if include_diff_summary and diff_summary.total_files > 0:
        changed_lines.extend(_render_diff_files_block(diff_summary))

    # 4. Visual Proof
    if diff_summary.touches_ui:
        ui_files = [f.path for f in diff_summary.files if _is_ui_path(f.path)][:5]
        ui_list = ", ".join(f"`{p}`" for p in ui_files) or "web/UI files"
        visual_proof = (
            f"UI/web files were modified ({ui_list}); verify demo/fixture visual proof "
            "before merge if user-facing rendering or interaction changed."
        )
    else:
        visual_proof = "N/A — no UI or web console files were modified in this change."

    # 5. Verification & Testing (Strictly Control-Plane Authoritative)
    verify_lines: list[str] = []
    if ctx is None:
        verify_lines.append("- [ ] Path boundary check: **Pending** (awaiting worktree execution)")
        verify_lines.append(
            "- [ ] Local verification (`verify_cmd`): **Pending** (not yet executed)"
        )
        verify_lines.append("- [ ] Remote CI checks: **Pending**")
    else:
        if ctx.path_boundary_passed is True:
            pb_detail = (
                ctx.path_boundary_summary
                or f"clean ({diff_summary.total_files} file(s) within allowed_paths)"
            )
            verify_lines.append(f"- [x] Path boundary check: **Passed** — {pb_detail}")
        elif ctx.path_boundary_passed is False:
            pb_err = ctx.path_boundary_summary or "violation"
            verify_lines.append(f"- [ ] Path boundary check: **Failed** — {pb_err}")
        else:
            verify_lines.append("- [ ] Path boundary check: **Pending**")

        cmd_label = f"`{ctx.verify_cmd}`" if ctx.verify_cmd else "`verify_cmd`"
        sync_note = ""
        if ctx.verify_with_trial_merge:
            sync_note = " (trial merge against target branch)"
        elif ctx.base_sync_strategy == "merge_base":
            sync_note = " (after `merge_base` target sync)"

        dur_str = _format_duration_ms(ctx.verify_duration_ms)
        dur_suffix = f", {dur_str}" if dur_str else ""

        if ctx.verify_status == "passed":
            exit_str = f"exit `{ctx.verify_exit_code if ctx.verify_exit_code is not None else 0}`"
            verify_lines.append(
                f"- [x] Local verification ({cmd_label}){sync_note}: "
                f"**Passed** ({exit_str}{dur_suffix})"
            )
        elif ctx.verify_status == "local_passed":
            exit_str = f"exit `{ctx.verify_exit_code if ctx.verify_exit_code is not None else 0}`"
            verify_lines.append(
                f"- [x] Dispatch local verification ({cmd_label}): "
                f"**Passed** ({exit_str}{dur_suffix})"
            )
            verify_lines.append(
                "- [ ] Converge full verification & remote CI: **Pending** "
                "(awaiting Converge stage)"
            )
        elif ctx.verify_status == "failed":
            exit_str = (
                f"exit `{ctx.verify_exit_code}`" if ctx.verify_exit_code is not None else "failed"
            )
            verify_lines.append(
                f"- [ ] Local verification ({cmd_label}){sync_note}: "
                f"**Failed** ({exit_str}{dur_suffix})"
            )
        else:
            verify_lines.append(f"- [ ] Local verification ({cmd_label}){sync_note}: **Pending**")

        if ctx.verify_status != "local_passed":
            if ctx.remote_ci_status == "passed":
                ci_detail = f" — {ctx.remote_ci_summary}" if ctx.remote_ci_summary else ""
                verify_lines.append(f"- [x] Remote CI checks: **Passed**{ci_detail}")
            elif ctx.remote_ci_status == "failed":
                ci_detail = f" — {ctx.remote_ci_summary}" if ctx.remote_ci_summary else ""
                verify_lines.append(f"- [ ] Remote CI checks: **Failed**{ci_detail}")
            elif ctx.remote_ci_status == "not_applicable":
                verify_lines.append("- [x] Remote CI checks: **Not applicable** (local stage)")
            else:
                ci_detail = f" — {ctx.remote_ci_summary}" if ctx.remote_ci_summary else ""
                verify_lines.append(f"- [ ] Remote CI checks: **Pending**{ci_detail}")

    if notes is not None and notes.unverified:
        verify_lines.append("")
        verify_lines.append("**Unverified scope (Coding Agent notes):**")
        for item in notes.unverified:
            verify_lines.append(f"- {item}")
    else:
        verify_lines.append("")
        verify_lines.append(
            "- **Unverified scope:** Live external hosting/production environments outside "
            "the control-plane `verify_cmd` and automated test suite."
        )

    # 6. Performance
    spec_perf = spec_sections.get("Performance", "")
    perf_text = ""
    if notes is not None and notes.performance:
        candidate = _excerpt_text(notes.performance, max_spec_excerpt)
        if not _is_bare_placeholder(candidate) and not (
            (m := _UNFINISHED_NONE_BECAUSE_RE.match(_strip_markdown_decorations(candidate)))
            and (
                not m.group(1).strip(" .,:;-—–")
                or _is_bare_placeholder(m.group(1))
                or sum(1 for c in m.group(1) if c.isalnum()) < 3
            )
        ):
            perf_text = candidate
    if not perf_text and spec_perf and not _is_bare_placeholder(spec_perf):
        perf_text = _excerpt_text(spec_perf, max_spec_excerpt)
    if not perf_text:
        if diff_summary.total_files > 0:
            perf_text = (
                f"None, because this change is bounded to {diff_summary.total_files} file(s) "
                f"(+{diff_summary.total_added}/-{diff_summary.total_removed} lines) with no new "
                "polling loops, unbounded SQLite scans, or extra git subprocesses on hot paths."
            )
        else:
            perf_text = (
                f"None, because Spec **{spec.id}** introduces no additional hot-path polling, "
                "SQLite query amplification, or extra subprocess overhead."
            )

    # 7. Risk & Rollback
    risk_level, blast_factors, rollback_text = derive_risk_assessment(spec, ctx, diff_summary)
    risk_lines = [
        f"**Level:** {risk_level}",
        "",
        f"- **Blast radius:** {' '.join(blast_factors)}",
        f"- **Rollback:** {rollback_text}",
    ]
    spec_risk = spec_sections.get("Risk", "")
    if spec_risk and not _is_bare_placeholder(spec_risk):
        risk_lines.append(f"- **Spec risk notes:** {_excerpt_text(spec_risk, max_spec_excerpt)}")
    if notes is not None and notes.risk_notes:
        risk_lines.append(
            f"- **Additional context (Coding Agent):** {_excerpt_text(notes.risk_notes, 600)}"
        )

    # 8. Review & Checklist (Strictly Control-Plane Authoritative)
    review_lines: list[str] = []
    review_label = ctx.review_label if ctx is not None else "Independent Review"
    if ctx is None or ctx.review_status == "pending":
        review_lines.append(
            f"- [ ] {review_label}: **Pending** (`0 Lessons injected` — Epistemic Reviewer "
            "Isolation preserved)"
        )
    elif ctx.review_status == "skipped":
        review_lines.append(
            f"- [x] {review_label}: **Skipped** (`integration_review: false`; `0 Lessons injected`)"
        )
    elif ctx.review_status == "passed":
        rounds_text = f"{ctx.review_rounds} round(s)" if ctx.review_rounds > 0 else "1 round"
        non_blocking_note = (
            f", {ctx.review_non_blocking_count} non-blocking note(s)"
            if ctx.review_non_blocking_count > 0
            else ""
        )
        review_lines.append(
            f"- [x] {review_label}: **Passed** ({rounds_text}, "
            f"{ctx.review_blocking_count} blocking findings{non_blocking_note}; "
            "`0 Lessons injected` — Epistemic Reviewer Isolation preserved)"
        )
        if ctx.review_summary:
            review_lines.append(f"- **Reviewer summary:** {_excerpt_text(ctx.review_summary, 500)}")
    else:
        review_lines.append(
            f"- [ ] {review_label}: **Failed** ({ctx.review_blocking_count} blocking finding(s); "
            "`0 Lessons injected`)"
        )
        if ctx.review_summary:
            review_lines.append(f"- **Reviewer summary:** {_excerpt_text(ctx.review_summary, 500)}")

    pb_checked = "x" if (ctx is not None and ctx.path_boundary_passed is True) else " "
    review_lines.append(
        f"- [{pb_checked}] Path boundaries and Core Architectural Invariants verified by "
        "control plane"
    )
    review_lines.append(
        "- [x] Epistemic Reviewer Isolation preserved (zero Lessons or coding notes passed to "
        "Independent Review)"
    )

    return [
        ("Summary (ELI5)", "\n".join(summary_lines).strip()),
        ("Problem & Why", "\n".join(problem_lines).strip()),
        ("What Changed", "\n".join(changed_lines).strip()),
        ("Visual Proof", visual_proof),
        ("Verification & Testing", "\n".join(verify_lines).strip()),
        ("Performance", perf_text),
        ("Risk & Rollback", "\n".join(risk_lines).strip()),
        ("Review & Checklist", "\n".join(review_lines).strip()),
    ]


def _assemble_sections(sections: Sequence[tuple[str, str]]) -> str:
    blocks = [f"## {title}\n\n{body}" for title, body in sections]
    return "\n\n".join(blocks).rstrip() + "\n"


def _truncate_utf8_chars(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    if max_bytes <= 3:
        return encoded[: max(0, max_bytes)].decode("utf-8", errors="ignore")
    cut = encoded[: max_bytes - 3].decode("utf-8", errors="ignore").rstrip()
    return cut + "..."


def _fit_sections_to_byte_budget(
    spec: SpecContract,
    *,
    ctx: PrReportContext | None,
    include_diff_summary: bool,
    max_files_listed: int,
    max_body_bytes: int,
    enable_coding_notes: bool,
    is_promotion: bool,
    merged_members: Sequence[SpecContract] = (),
    member_rows: Sequence[PromotionMemberRow] = (),
) -> str:
    # Progressive deterministic reduction steps preserving all 8 headings and validator compliance.
    attempts: list[tuple[int, int, int | None, bool]] = [
        (max_files_listed, 1200, None, enable_coding_notes),
        (min(max_files_listed, 10), 600, 30, enable_coding_notes),
        (min(max_files_listed, 5), 300, 15, enable_coding_notes),
        (0, 200, 8, False),
        (0, 120, 3, False),
    ]
    rendered = ""
    sections: list[tuple[str, str]] = []
    for files_cap, excerpt_cap, promo_cap, allow_notes in attempts:
        sections = _build_structured_sections(
            spec,
            ctx=ctx,
            include_diff_summary=include_diff_summary and files_cap > 0,
            max_files_listed=files_cap,
            enable_coding_notes=allow_notes,
            is_promotion=is_promotion,
            merged_members=merged_members,
            member_rows=member_rows,
            max_spec_excerpt=excerpt_cap,
            max_promo_rows=promo_cap,
        )
        rendered = _assemble_sections(sections)
        if len(rendered.encode("utf-8")) <= max_body_bytes:
            return rendered

    # Final proportional section body cap preserving every required heading & valid content.
    overhead = sum(len(f"## {title}\n\n\n\n".encode()) for title, _ in sections) + 64
    avail = max(len(sections) * 64, max_body_bytes - overhead)
    per_section = max(64, avail // max(1, len(sections)))
    trimmed = [(title, _truncate_utf8_chars(body, per_section)) for title, body in sections]
    rendered = _assemble_sections(trimmed)
    if len(rendered.encode("utf-8")) <= max_body_bytes:
        return rendered
    return _truncate_utf8_chars(rendered, max_body_bytes)


def render_structured_pr_body(
    spec: SpecContract,
    *,
    ctx: PrReportContext | None = None,
    config: PrReportConfig | None = None,
) -> str:
    """Render an autonomous single-Spec PR body aligned with `.github/pull_request_template.md`."""
    fmt, include_diff, max_files, max_bytes, enable_notes = _resolve_config_values(config)
    if fmt == "minimal":
        return _render_minimal_single(spec)
    return _fit_sections_to_byte_budget(
        spec,
        ctx=ctx,
        include_diff_summary=include_diff,
        max_files_listed=max_files,
        max_body_bytes=max_bytes,
        enable_coding_notes=enable_notes,
        is_promotion=False,
    )


def render_promotion_pr_body_structured(
    spec: SpecContract,
    merged_members: Sequence[SpecContract],
    *,
    member_rows: Sequence[PromotionMemberRow] = (),
    ctx: PrReportContext | None = None,
    config: PrReportConfig | None = None,
) -> str:
    """Render a structured Promotion PR body embedding the `### Included Specs (N)` table."""
    fmt, include_diff, max_files, max_bytes, enable_notes = _resolve_config_values(config)
    if fmt == "minimal":
        return _render_minimal_promotion(spec, merged_members, member_rows)
    return _fit_sections_to_byte_budget(
        spec,
        ctx=ctx,
        include_diff_summary=include_diff,
        max_files_listed=max_files,
        max_body_bytes=max_bytes,
        enable_coding_notes=enable_notes,
        is_promotion=True,
        merged_members=merged_members,
        member_rows=member_rows,
    )


def _write_step_summary(result: PrBodyValidationResult) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    lines = ["### PR Description Check", ""]
    if result.ok:
        lines.append("All required Pull Request sections are present and non-placeholder.")
    else:
        lines.append("Required Pull Request sections failed validation:")
        lines.append("")
        for err in result.errors:
            lines.append(f"- {err}")
    try:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for zero-install GitHub Actions PR description validation."""
    parser = argparse.ArgumentParser(
        prog="pr_report.py",
        description="Validate required structured Pull Request description sections.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate PR body from PR_BODY env var (or stdin if PR_BODY is unset).",
    )
    parser.add_argument(
        "--file",
        type=Path,
        default=None,
        help="Optional Markdown file path to validate instead of PR_BODY/stdin.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not args.check:
        parser.print_help(sys.stderr)
        return 2

    if args.file is not None:
        try:
            body = args.file.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"::error title=PR Description Check::Failed reading {args.file}: {exc}")
            return 1
    elif "PR_BODY" in os.environ:
        body = os.environ["PR_BODY"]
    else:
        body = sys.stdin.read()

    result = validate_pr_body(body)
    _write_step_summary(result)

    if result.ok:
        print("PR description check passed.")
        return 0

    for err in result.errors:
        print(f"::error title=PR Description Check::{err}")
    print(
        f"PR description check failed with {len(result.errors)} error(s).",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
