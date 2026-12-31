"""Stdlib-only PR description validator, coding-notes parser, and structured PR renderer.

Uses ONLY Python 3.12 stdlib imports so `.github/workflows/pr-description.yml` can execute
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

DEFAULT_REQUIRED_SECTIONS: tuple[str, ...] = ("Problem & Why", "Performance", "Risk & Rollback")
DEFAULT_MAX_BODY_LENGTH = 65_536
DEFAULT_MAX_BODY_BYTES = 48 * 1024
DEFAULT_MAX_CHANGED_FILES = 30

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*))?$")
_PLACEHOLDER_RE = re.compile(
    r"^(?:(?:n/?a|none)\s*[—–:\-,]+\s*)*"
    r"(?:|n/?a|none|no|nothing|tbd|todo|tba|wip|-+|\.{3}|placeholder|fill in|<[^>]+>)$",
    re.I,
)
_NONE_BECAUSE_RE = re.compile(r"^(?:none|no|n/?a)(?:\s*,\s*|\s+)because\b(.*)$", re.I)
_RISK_RE = re.compile(
    r"^(?:[-*+]\s+)?(?:\*\*|__)?(level|blast\s+radius|rollback|risk|mitigation)"
    r"(?:\*\*|__)?\s*:?\s*(?:\*\*|__)?\s*(.*)$",
    re.I,
)
_NOTES_RE = re.compile(
    r"(?:^|\n) {0,3}(`{3,}|~{3,})[ \t]*forgecruise-pr-notes[ \t]*\n"
    r"([\s\S]*?)\n {0,3}\1[ \t]*(?=\n|$)",
    re.I,
)
_SECRET_RE = re.compile(
    r"(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|PRIVATE-TOKEN:\s*\S+|Authorization:\s*\S+(?:\s+\S+)?"
    r"|(?-i:Bearer)\s+[A-Za-z0-9._\-+/=]{6,}"
    r"|\bBasic\s+(?-i:(?=[A-Za-z0-9+/]*[0-9A-Z+/=]))(?-i:[a-zA-Z0-9+/]{6,}={0,2})"
    r"|gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}"
    r"|gl(?:pat|rt|dt|cbt|oas|ft)-[A-Za-z0-9_\-]{6,}"
    r"|ATBB[A-Za-z0-9_\-]{6,}|ATCTT[A-Za-z0-9_\-=]{6,}|BBDC-[A-Za-z0-9_\-]{6,}"
    r"|\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}\b|\bAIza[0-9A-Za-z_-]{35}|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b)",
    re.I,
)
_CRED_RE = re.compile(
    r"(?<![\w-])((?:\w+_)?(?:token|password|secret|api_key)=|"
    r"--(?:token|password|secret|api-key)(?:=|[ \t]+))"
    r"""(?:"[^"\n]*"|'[^'\n]*'|[^\s`]+)""",
    re.I,
)
_URL_USER_RE = re.compile(r"(https?|ssh)://([^/\s]+)@", re.I)
_HTML_RE = re.compile(
    r"<!--[\s\S]*?-->|<(script|style)\b[^>]*>[\s\S]*?</\1\s*>|"
    r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^<>]*?)?/?>",
    re.I,
)


@dataclass(frozen=True)
class PrBodyValidationResult:
    ok: bool
    errors: list[str] = field(default_factory=list)
    checked_sections: tuple[str, ...] = ()


@dataclass(frozen=True)
class CodingPrNotes:
    eli5: str = ""
    problem_and_why: str = ""
    what_changed: list[str] = field(default_factory=list)
    performance: str = ""
    risk_notes: str = ""
    unverified: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PromotionMemberRow:
    spec_id: str
    title: str
    owner: str | None = None
    pr_number: int | None = None
    merge_sha: str | None = None


@dataclass(frozen=True)
class PrReportContext:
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


def _without_comments(lines: list[str]) -> str:
    """Match whole backtick runs on one line, leaving comments inside code visible."""
    hidden = False
    output = []
    for line in lines:
        if not hidden and "<!--" not in line:
            output.append(line + "\n")
            continue
        tokens = list(re.finditer(r"`+|<!--|-->", line))
        last = {len(m[0]): m.start() for m in tokens if m[0][0] == "`"}
        start = width = 0
        for m in tokens:
            token = m[0]
            if hidden:
                if token == "-->":
                    hidden, start = False, m.end()
            elif token[0] == "`":
                if width == len(token):
                    width = 0
                elif not width and last[len(token)] > m.start():
                    width = len(token)
            elif not width and token == "<!--":
                output.append(line[start : m.start()] + "\x00")
                hidden = True
        if not hidden:
            output.append(line[start:] + "\n")
    return "".join(output)


def _split_sections(text: str, *, for_spec: bool = False) -> dict[str, str]:
    lines: list[str] = []
    fence: tuple[str, int] | None = None
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if fence:
            s = line.lstrip(" ")
            ok = len(line) - len(s) <= 3 and s.startswith(fence[0] * fence[1])
            fence = None if ok and set(s.rstrip(" \t")) == {fence[0]} else fence
            lines.append(line if for_spec else "")
        elif (fm := _FENCE_RE.match(line)) and (fm.group(1)[0] == "~" or "`" not in fm.group(2)):
            fence = (fm.group(1)[0], len(fm.group(1)))
            lines.append(line if for_spec else "")
        else:
            lines.append("" if not for_spec and line.startswith(("    ", "\t")) else line)
    doc = "\n".join(lines) if for_spec else _without_comments(lines)
    secs: dict[str, list[str]] = {}
    cur, aliases = None, {"scope": "Scope & Non-Goals", "problem & why": "Problem"}
    for line in doc.split("\n"):
        if (hm := _HEADING_RE.match(line)) and len(hm.group(1)) <= 2:
            raw_t = (hm.group(2) or "").rstrip()
            pre = raw_t.rstrip("#")
            title = pre.rstrip() if not pre or pre[-1] in " \t" else raw_t
            key = " ".join(title.split()).lower()
            cur = aliases.get(key, title) if for_spec else key
            secs.setdefault(cur, [])
        elif not hm and cur is not None:
            secs[cur].append(line.replace("\x00", " "))
    if not for_spec:
        return {k: "\n".join(ls).strip() for k, ls in secs.items()}
    return {
        k: v
        for k, ls in secs.items()
        if (v := re.sub(r"<!--[\s\S]*?-->", "", "\n".join(ls)).strip())
    }


def _is_placeholder(text: str) -> bool:
    s = re.sub(r"^(?:>\s*)+|^[-*+]\s+(?:\[[ xX]\]\s+)?", "", text.strip())
    return bool(
        _PLACEHOLDER_RE.match(
            " ".join(s.replace("**", "").replace("__", "").strip(" .,:;!—–-_()[]{}\"'`").split())
        )
    )


def _check_section(name: str, key: str, content: str) -> str | None:
    good, bad = 0, []
    for ln in (x.strip() for x in content.splitlines() if x.strip()):
        if "performance" in key:
            s = re.sub(r"^(?:>\s*)+|^[-*+]\s+", "", ln).replace("**", "").replace("__", "").strip()
            if nb := _NONE_BECAUSE_RE.match(s.strip("`")):
                if _is_placeholder(nb.group(1)):
                    return "Section `## Performance` has an unfinished `None, because`."
                good += 1
            elif not _is_placeholder(s):
                good += 1
        elif "risk" in key and (m := _RISK_RE.match(ln)):
            fld, val = m.group(1).strip(), m.group(2).strip()
            if fld.lower() == "level":
                lv = val.strip(" .,:;!—–-_")
                good += int(
                    bool(lv)
                    and lv.lower() not in {"low", "medium", "high"}
                    and not _is_placeholder(lv)
                )
            elif val:
                (bad.append(fld) if _is_placeholder(val) else (good := good + 1))
        elif not _is_placeholder(ln):
            good += 1
    if not good:
        return f"Section `## {name}` is empty or placeholder-only."
    return f"Section `## {name}` has placeholder(s): {', '.join(bad)}." if bad else None


def validate_pr_body(
    body: str,
    *,
    required_sections: tuple[str, ...] = DEFAULT_REQUIRED_SECTIONS,
    max_body_length: int = DEFAULT_MAX_BODY_LENGTH,
) -> PrBodyValidationResult:
    """Validate required PR sections exist and contain non-placeholder answers."""
    req = tuple(required_sections)
    if not body or not body.strip() or len(body) > max_body_length:
        msg = "PR description is empty." if not body or not body.strip() else "PR body too long."
        return PrBodyValidationResult(False, [msg], req)
    secs, errs = _split_sections(body), []
    for name in req:
        key = " ".join(name.split()).lower()
        if key not in secs:
            errs.append(f"Missing required section heading: `## {name}`.")
        elif err := _check_section(name, key, secs[key]):
            errs.append(err)
    return PrBodyValidationResult(not errs, errs, req)


def _scrub(text: str, secrets: Sequence[str] = ()) -> str:
    s = text or ""
    for sec in sorted((item for item in secrets if item), key=len, reverse=True):
        s = s.replace(sec, "[REDACTED]")
        if (q := urllib.parse.quote(sec, safe="")) and q != sec:
            s = s.replace(q, "[REDACTED]")
    s = _SECRET_RE.sub("[REDACTED]", _CRED_RE.sub(r"\1[REDACTED]", s))
    return _URL_USER_RE.sub(
        lambda m: m.group() if m.group().lower() == "ssh://git@" else f"{m.group(1)}://[REDACTED]@",
        s,
    )


def _clean(
    text: str, secrets: Sequence[str] = (), cap: int | None = 800, single: bool = False
) -> str:
    s = _HTML_RE.sub("", _scrub(text, secrets)).replace("<!--", "").replace("-->", "")
    # Removing comments can join credential fragments; scrub again before splitting/truncating.
    s = _scrub(s, secrets)
    lines = [
        ln
        for raw in s.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if (ln := re.sub(r"^(?:#{1,6}(?:[ \t]+|$))+", "", raw.strip()).lstrip())
        and not ln.startswith(("```", "~~~"))
    ]
    joined = (" ".join(lines) if single else "\n".join(lines)).strip()
    return (
        joined[: max(0, cap - 3)].rstrip() + "..."
        if cap is not None and len(joined) > cap
        else joined
    )


def _clean_list(val: Any, secrets: Sequence[str] = (), limit: int = 10) -> list[str]:
    if isinstance(val, list):
        val = "\n".join(x for x in val if isinstance(x, str))
    if not isinstance(val, str):
        return []
    # Scrub multiline secrets before splitting bullets or applying the item limit.
    rows = _scrub(val, secrets).splitlines()
    return [
        c for x in rows if (c := _clean(re.sub(r"^[-*+]\s+", "", x.strip()), secrets, 300, True))
    ][:limit]


def parse_coding_pr_notes(raw_output: str, *, secrets: Sequence[str] = ()) -> CodingPrNotes | None:
    """Fail-safely parse the last fenced ```` ```forgecruise-pr-notes ```` JSON block."""
    tail = (raw_output or "")[-DEFAULT_MAX_BODY_LENGTH:].replace("\r\n", "\n").replace("\r", "\n")
    matches = list(_NOTES_RE.finditer(tail))
    if not matches or not (payload := matches[-1].group(2).strip()):
        return None
    try:
        parsed = json.loads(payload)
        json.dumps(parsed, ensure_ascii=False).encode()
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None

    def _s(k: str, n: int, one: bool = False) -> str:
        v = parsed.get(k)
        if isinstance(v, list):
            v = " ".join(str(i).strip() for i in v if isinstance(i, (str, int, float)))
        return _clean(v if isinstance(v, str) else "", secrets, n, one)

    notes = CodingPrNotes(
        eli5=_s("eli5", 600, True),
        problem_and_why=_s("problem_and_why", 1200),
        what_changed=_clean_list(parsed.get("what_changed"), secrets, 12),
        performance=_s("performance", 600),
        risk_notes=_s("risk_notes", 800, True),
        unverified=_clean_list(parsed.get("unverified"), secrets, 10),
    )
    return notes if any(vars(notes).values()) else None


def parse_spec_sections(body_markdown: str) -> dict[str, str]:
    """Extract canonical Spec Markdown sections (`Goal`, `Scope & Non-Goals`, etc.)."""
    return _split_sections(body_markdown, for_spec=True) if body_markdown.strip() else {}


def _render_report(
    spec: SpecContract,
    ctx: PrReportContext | None,
    config: PrReportConfig | None,
    rows: Sequence[PromotionMemberRow] | None = None,
    *,
    secrets: Sequence[str] = (),
) -> str:
    """Reserve control-plane outcomes and required answers before optional Markdown blocks."""
    c = ctx or PrReportContext()
    budget = config.max_body_bytes if config else DEFAULT_MAX_BODY_BYTES
    minimal = config is not None and config.format == "minimal"
    problem, perf, risk = DEFAULT_REQUIRED_SECTIONS
    summary, changes, visual = "Summary (ELI5)", "What Changed", "Visual Proof"
    verify, review = "Verification & Testing", "Review & Checklist"
    order = (summary, problem, changes, visual, verify, perf, risk, review)
    sections: dict[str, list[str]] = {name: [] for name in order}

    def add(name: str, text: str) -> bool:
        nonlocal budget
        text = re.sub(r"<!--.*?-->", "", _scrub(text, secrets), flags=re.S)
        # Removing comments can join credential fragments. Budget the redacted result.
        text = _scrub(text.replace("<!--", "").replace("-->", "").strip(), secrets)
        if not text:
            return False
        prefix = "" if minimal or sections[name] else f"## {name}\n\n"
        block = f"{prefix}{text}\n"
        cost = len(block.encode()) + int(not sections[name])
        if cost > budget:
            return False
        sections[name].append(block)
        budget -= cost
        return True

    promo = rows is not None
    target = spec.target_branch
    if minimal:
        if promo:
            intro = (
                f"Consolidated Promotion Pull Request for **{spec.id}**: "
                f"`{spec.promote_from}` -> `{target}`."
            )
        else:
            intro = (
                f"Autonomous Pull Request for **{spec.id}** (`{spec.kind.value}`).\n\n"
                f"Target branch: `{target}`"
            )
        if not add(summary, intro):
            add(summary, "Autonomous Pull Request")
    else:
        notes = (
            c.coding_notes if not config or config.enable_coding_notes else None
        ) or CodingPrNotes()
        # Scrub the complete Spec Markdown before splitting into sections so multiline
        # secrets straddling headings or output cuts never leak partial fragments.
        source = parse_spec_sections(_scrub(spec.body_markdown, secrets))
        files = list(dict.fromkeys(p.removeprefix("./") for p in c.changed_files if p))
        strategy = c.merge_strategy or spec.merge_strategy or ("merge" if promo else "squash")
        revert = "git revert -m 1 <merge_sha>" if strategy == "merge" else "git revert <merge_sha>"
        rollback = "Revert rebased commits" if strategy == "rebase" else f"Run `{revert}`"
        add(risk, f"- **Rollback:** {rollback} on the target branch.")

        # Allocate control-plane outcomes before any variable-length narrative.
        status = {"passed": "Passed", "failed": "Failed", "skipped": "Skipped"}
        local = status.get(c.verify_status, "Pending")
        if c.verify_status == "dispatch_passed":
            local = "Dispatch local passed, Converge verification **Pending**"
        mode = f" (`{c.verify_mode}`)" if c.verify_mode else ""
        ci = "Pending" if c.remote_ci_status == "not_applicable" else c.remote_ci_status.title()
        boundary = {True: "Passed", False: "Failed", None: "Pending"}[c.path_boundary_passed]
        add(
            verify,
            f"- **Local verification:** {local}{mode}\n"
            f"- **Remote CI:** {ci}\n- **Path boundary:** {boundary}",
        )
        rounds = max(1, c.review_rounds)
        result = {
            "passed": f"Passed ({rounds} round(s), {c.autofix_rounds} auto-fix round(s))",
            "dispatch_passed": f"Dispatch passed ({rounds} round(s)), Converge **Pending**",
            "failed": f"Failed ({rounds} round(s), {c.review_blocking_count} blocking)",
            "skipped": "Skipped",
        }.get(c.review_status, "Pending")
        add(review, f"- **{c.review_label}:** {result} (`0 Lessons injected`)")

        def answer(name: str, *options: str, fallback: str) -> None:
            for value in options:
                clean = _clean(value, secrets, cap=900)
                if clean and not _check_section(name, name.lower(), clean) and add(name, clean):
                    return
            add(name, fallback)

        # Hold enough room for the Problem heading and its short fallback.
        fallback = "Implements the changes requested by the linked Spec."
        reserve = len(f"## {problem}\n\n{fallback}\n\n".encode())
        budget -= reserve
        answer(
            perf,
            notes.performance,
            source.get(perf, ""),
            fallback="Performance impact has not been measured.",
        )
        budget += reserve
        answer(
            problem,
            notes.problem_and_why,
            source.get("Problem", ""),
            source.get("Why", ""),
            source.get("Goal", ""),
            f"Delivers `{spec.id}` ({spec.title}) for `{target}`.",
            fallback=fallback,
        )
        if promo:
            add(risk, f"- Branch `{spec.promote_from}` retained (`delete_source_branch=False`).")

        branch = c.branch_name or (spec.promote_from if promo else f"fc/{spec.id}-{spec.slug}")
        meta = f"**Spec:** `{spec.id}` (`{spec.kind.value}`) · **Target:** `{target}`"
        meta += f" · **Branch:** `{branch}`"
        if c.head_sha:
            meta += f" · **Head:** `{c.head_sha[:8]}`"
        add(summary, meta)
        add(risk, f"- **Blast radius:** Targets `{target}` ({len(files)} file(s)).")

    if rows and add(
        changes,
        f"### Included Specs ({len(rows)})\n\n"
        "| Spec | Title | Owner | Sub-PR | Merge SHA |\n| --- | --- | --- | --- | --- |",
    ):
        for i, row in enumerate(rows):
            title = _clean(row.title, secrets, single=True).replace("|", "\\|")
            owner = _clean(row.owner or "-", secrets, single=True).replace("|", "\\|")
            pr = f"#{row.pr_number}" if row.pr_number is not None else "-"
            sha = f"`{row.merge_sha[:8]}`" if row.merge_sha else "-"
            if not add(changes, f"| `{row.spec_id}` | {title} | {owner} | {pr} | {sha} |"):
                add(changes, f"\n_... and {len(rows) - i} more Spec(s) omitted._")
                break
    elif promo:
        add(changes, f"_Promoting commits from `{spec.promote_from}`._")

    if not minimal:
        answer(
            summary,
            notes.eli5,
            source.get("Goal", ""),
            fallback=_clean(spec.title, secrets, single=True),
        )
        if cmd := c.verify_cmd or spec.verify_cmd:
            add(verify, f"- **Command:** `{' '.join(_scrub(cmd, secrets).splitlines())}`")
        if c.remote_ci_summary and c.remote_ci_status != "not_applicable":
            add(verify, f"- **CI summary:** {_clean(c.remote_ci_summary, secrets, single=True)}")
        for item in _clean_list(notes.unverified, secrets):
            add(verify, f"- **Unverified:** {item}")
        if notes.risk_notes and not _is_placeholder(notes.risk_notes):
            add(risk, f"- **Notes:** {_clean(notes.risk_notes, secrets, single=True)}")
        add(
            review,
            f"- **Findings summary:** {c.review_blocking_count} blocking, "
            f"{c.review_non_blocking_count} non-blocking, {c.review_refuted_count} refuted\n"
            f"- [{'x' if c.review_status == 'passed' else ' '}] {c.review_label} completed\n"
            "- [x] Zero legacy HTML metadata comments (`fc/state` is single source of truth)",
        )
        ui = [p for p in files if p.startswith(("web/", "ui/")) or p.endswith((".tsx", ".css"))]
        add(visual, "UI files changed." if ui else "N/A — no UI files.")
        for item in _clean_list(notes.what_changed, secrets):
            add(changes, f"- {item}")
        if files and (not config or config.include_diff_summary):
            limit = config.max_changed_files_listed if config else DEFAULT_MAX_CHANGED_FILES
            add(changes, f"Changed **{len(files)}** file(s).")
            for i, path in enumerate(files):
                path = " ".join(_scrub(path, secrets).splitlines())
                if i >= limit or not add(changes, f"- `{path}`"):
                    add(changes, f"- _... {len(files) - i} more omitted._")
                    break
        if not sections[changes]:
            add(changes, f"- Implements `{spec.id}`: {_clean(spec.title, secrets, single=True)}.")
    body = "\n".join("".join(blocks) for blocks in sections.values() if blocks)
    return _scrub(body, secrets)


def render_structured_pr_body(
    spec: SpecContract,
    *,
    ctx: PrReportContext | None = None,
    config: PrReportConfig | None = None,
    secrets: Sequence[str] = (),
) -> str:
    return _render_report(spec, ctx, config, secrets=secrets)


def render_promotion_pr_body_structured(
    spec: SpecContract,
    merged_members: Sequence[SpecContract],
    *,
    member_rows: Sequence[PromotionMemberRow] = (),
    ctx: PrReportContext | None = None,
    config: PrReportConfig | None = None,
    secrets: Sequence[str] = (),
) -> str:
    rows = member_rows or [PromotionMemberRow(m.id, m.title, m.owner) for m in merged_members]
    return _render_report(spec, ctx, config, rows, secrets=secrets)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `python3 forgecruise/pr_report.py --check`."""
    p = argparse.ArgumentParser(description="Validate required sections in a PR description.")
    p.add_argument("--check", action="store_true")
    p.add_argument("--file", type=Path, default=None)
    p.add_argument("--required-section", action="append", dest="required_sections", default=None)
    args = p.parse_args(list(argv) if argv is not None else None)
    if not args.check:
        p.print_help()
        return 2
    try:
        if args.file is not None:
            with args.file.open(encoding="utf-8") as fh:
                body = fh.read(DEFAULT_MAX_BODY_LENGTH + 1)
        elif "PR_BODY" in os.environ:
            body = os.environ["PR_BODY"]
        else:
            body = sys.stdin.read(DEFAULT_MAX_BODY_LENGTH + 1)
    except (OSError, UnicodeError) as exc:
        print(f"Cannot read PR description: {exc}", file=sys.stderr)
        return 2
    res = validate_pr_body(
        body, required_sections=tuple(args.required_sections or DEFAULT_REQUIRED_SECTIONS)
    )
    if sp := os.environ.get("GITHUB_STEP_SUMMARY", "").strip():
        msg = ["Passed."] if res.ok else ["Failed:", "", *(f"- {e}" for e in res.errors)]
        try:
            with Path(sp).open("a", encoding="utf-8") as fh:
                fh.write("\n".join(["### PR Description Section Check", "", *msg]) + "\n")
        except OSError:
            pass
    if res.ok:
        print(f"PR description check passed ({', '.join(res.checked_sections)}).")
        return 0
    for err in res.errors:
        print(f"::error title=PR Description Check::{err}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
