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
_CODE_OR_COMMENT_RE = re.compile(r"(`+)[^\n]*?\1|<!--[\s\S]*?(?:-->|$)")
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
    doc = "\n".join(lines)
    if not for_spec:
        doc = _CODE_OR_COMMENT_RE.sub(lambda m: m.group(0) if m.group(1) else "\x00", doc)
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
    for sec in secrets:
        if sec:
            s = s.replace(sec, "[REDACTED]")
            if (q := urllib.parse.quote(sec, safe="")) and q != sec:
                s = s.replace(q, "[REDACTED]")
    s = _SECRET_RE.sub("[REDACTED]", _CRED_RE.sub(r"\1[REDACTED]", s))
    return _URL_USER_RE.sub(
        lambda m: m.group() if m.group().lower() == "ssh://git@" else f"{m.group(1)}://[REDACTED]@",
        s,
    )


def _clean(text: str, secrets: Sequence[str] = (), cap: int = 800, single: bool = False) -> str:
    s = _HTML_RE.sub("", _scrub(text, secrets)).replace("<!--", "").replace("-->", "")
    lines = [
        ln
        for raw in s.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if (ln := re.sub(r"^(?:#{1,6}(?:[ \t]+|$))+", "", raw.strip()).lstrip())
        and not ln.startswith(("```", "~~~"))
    ]
    joined = (" ".join(lines) if single else "\n".join(lines)).strip()
    return joined[: max(0, cap - 3)].rstrip() + "..." if len(joined) > cap else joined


def _clean_list(val: Any, secrets: Sequence[str] = (), limit: int = 10) -> list[str]:
    rows = val.splitlines() if isinstance(val, str) else (val if isinstance(val, list) else [])
    return [
        c
        for x in rows
        if isinstance(x, str)
        and (c := _clean(re.sub(r"^[-*+]\s+", "", x.strip()), secrets, 300, True))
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


def _trunc(text: str, max_bytes: int) -> str:
    raw = text.encode()
    if max_bytes <= 0 or len(raw) <= max_bytes:
        return "" if max_bytes <= 0 else text
    suffix = "\n... [truncated]"
    sb = len(suffix.encode())
    if max_bytes <= sb:
        return raw[:max_bytes].decode("utf-8", errors="ignore")
    body = raw[: max_bytes - sb].decode("utf-8", errors="ignore").rstrip()
    return f"{body.rsplit('`', 1)[0].rstrip() if body.count('`') % 2 else body}{suffix}"


def _specs_table(
    members: Sequence[SpecContract],
    rows: Sequence[PromotionMemberRow],
    promote_from: str | None,
    max_rows: int | None = None,
) -> str:
    items = list(rows) or [PromotionMemberRow(m.id, m.title, m.owner) for m in members]
    if not items:
        return f"_Promoting commits from `{promote_from or 'integration-branch'}`._"
    shown = items if max_rows is None else items[: max(1, max_rows)]
    hdr = f"### Included Specs ({len(items)})\n\n| Spec | Title | Owner | Sub-PR | Merge SHA |"
    lines = [hdr, "| --- | --- | --- | --- | --- |"]
    for r in shown:
        t, o = r.title.replace("|", "\\|"), (r.owner or "-").replace("|", "\\|")
        pr = f"#{r.pr_number}" if r.pr_number is not None else "-"
        sha = f"`{r.merge_sha[:8]}`" if r.merge_sha else "-"
        lines.append(f"| `{r.spec_id}` | {t} | {o} | {pr} | {sha} |")
    if len(shown) < len(items):
        lines.append(f"\n_... and {len(items) - len(shown)} more Spec(s) omitted._")
    return "\n".join(lines)


def _strip_comments(text: str) -> str:
    return re.sub(r"<!--[\s\S]*?-->", "", text).replace("<!--", "").replace("-->", "").strip()


def _render_report(
    spec: SpecContract,
    *,
    ctx: PrReportContext | None,
    config: PrReportConfig | None,
    is_promo: bool,
    members: Sequence[SpecContract] = (),
    rows: Sequence[PromotionMemberRow] = (),
) -> str:
    c = ctx or PrReportContext()
    max_files = max(1, int(getattr(config, "max_changed_files_listed", DEFAULT_MAX_CHANGED_FILES)))
    max_bytes = int(getattr(config, "max_body_bytes", DEFAULT_MAX_BODY_BYTES))
    notes = c.coding_notes if bool(getattr(config, "enable_coding_notes", True)) else None
    spec_secs = parse_spec_sections(getattr(spec, "body_markdown", "") or "")
    changed = list(
        dict.fromkeys(
            re.sub(r"^(?:\./)+", "", r.strip().replace("\\", "/"))
            for r in c.changed_files
            if r.strip()
        )
    )
    kind, target = getattr(spec.kind, "value", str(spec.kind)), str(spec.target_branch)
    branch = c.branch_name or (spec.promote_from if is_promo else f"fc/{spec.id}-{spec.slug}")
    meta = f"**Spec:** `{spec.id}` (`{kind}`) · **Target:** `{target}` · **Branch:** `{branch}`"
    if c.head_sha:
        meta += f" · **Head:** `{c.head_sha[:8]}`"

    eli5 = _clean(notes.eli5, cap=600, single=True) if notes and notes.eli5 else ""
    if not eli5 or _check_section("Summary", "summary", eli5):
        g = _clean(spec_secs.get("Goal", ""), cap=300, single=True)
        eli5 = (
            f"Promotes {len(rows) or len(members) or 'changes'} into `{target}`."
            if is_promo
            else (g or f"Implements **{spec.id}**: {spec.title}.")
        )

    p_srcs = (
        notes.problem_and_why if notes else "",
        spec_secs.get("Problem", ""),
        spec_secs.get("Why", ""),
        spec_secs.get("Goal", ""),
    )
    probs = [s for x in p_srcs if (s := _clean(x, cap=900)) and not _check_section("P", "p", s)]
    prob_body = (
        "\n\n".join(dict.fromkeys(probs[:2]))
        or f"Delivers `{spec.id}` ({spec.title}) for `{target}`."
    )
    highlights = _clean_list(notes.what_changed) if notes and notes.what_changed else []
    inc_diff = bool(getattr(config, "include_diff_summary", True))

    def _changed_md(flim: int, mlim: int | None = None, hi: bool = True) -> str:
        parts = [_specs_table(members, rows, spec.promote_from, mlim)] if is_promo else []
        if hi and highlights:
            parts.append("\n".join(f"- {h}" for h in highlights[:8]))
        if inc_diff and changed:
            ls = [f"Changed **{len(changed)}** file(s).\n", *(f"- `{p}`" for p in changed[:flim])]
            if flim < len(changed):
                ls.append(f"- _... {len(changed) - flim} more omitted._")
            parts.append("\n".join(ls))
        return "\n\n".join(parts) or f"- Implements `{spec.id}`: {spec.title}."

    ui = [p for p in changed if p.startswith(("web/", "ui/")) or p.endswith((".tsx", ".css"))][:5]
    visual = f"UI modified ({', '.join(f'`{p}`' for p in ui)})." if ui else "N/A — no UI files."

    vcmd = c.verify_cmd or getattr(spec, "verify_cmd", None)
    vl = f"`{' '.join(_scrub(vcmd).splitlines())}`" if vcmd else "`verify_cmd`"
    ms = f" (`{c.verify_mode}`)" if c.verify_mode else ""
    v_map = {
        "passed": f"Passed — {vl}{ms}",
        "dispatch_passed": f"Dispatch local passed — {vl}{ms}; Converge verification **Pending**",
        "failed": f"Failed — {vl}{ms}",
    }
    rsum = _clean(c.remote_ci_summary, single=True)
    ci = "Pending" if c.remote_ci_status == "not_applicable" else c.remote_ci_status.title()
    ci = f"{ci} ({rsum})" if rsum and c.remote_ci_status != "not_applicable" else ci
    pb = (
        "Passed"
        if c.path_boundary_passed is True
        else ("Pending" if c.path_boundary_passed is None else "Failed")
    )
    verify_body = f"- **Local verification:** {v_map.get(c.verify_status, f'Pending — {vl}{ms}')}\n- **Remote CI:** {ci}\n- **Path boundary:** {pb}"
    if notes and (unv := _clean_list(notes.unverified)[:5]):
        verify_body += "\n\n**Unverified:**\n" + "\n".join(f"- {u}" for u in unv)

    perf = "Performance impact has not been measured."
    for src in (notes.performance if notes else "", spec_secs.get("Performance", "")):
        if (p := _clean(src, cap=600)) and not _check_section("Performance", "performance", p):
            perf = p
            break

    strat = c.merge_strategy or (spec.merge_strategy.value if spec.merge_strategy else None)
    if strat == "merge" or (is_promo and not strat):
        rb = f"Run `git revert -m 1 <merge_sha>` on `{target}`."
    else:
        rb = (
            f"Revert rebased commits on `{target}`."
            if strat == "rebase"
            else f"Run `git revert <merge_sha>` on `{target}`."
        )
    if is_promo and spec.promote_from:
        rb += f" Branch `{spec.promote_from}` retained (`delete_source_branch=False`)."
    risk_body = (
        f"- **Blast radius:** Targets `{target}` ({len(changed)} file(s)).\n- **Rollback:** {rb}"
    )
    if (
        notes
        and notes.risk_notes
        and (rn := _clean(notes.risk_notes, cap=800, single=True))
        and not _is_placeholder(rn)
    ):
        risk_body += f"\n- **Notes:** {rn}"

    rr = max(1, c.review_rounds)
    r_map = {
        "passed": f"Passed ({rr} round(s), {c.autofix_rounds} auto-fix round(s))",
        "dispatch_passed": f"Dispatch passed ({rr} round(s)); Converge **Pending**",
        "skipped": "Skipped",
        "failed": f"Failed ({rr} round(s), {c.review_blocking_count} blocking)",
    }
    b, nb, rf = c.review_blocking_count, c.review_non_blocking_count, c.review_refuted_count
    rk = "x" if c.review_status == "passed" else " "
    review_body = (
        f"- **{c.review_label}:** {r_map.get(c.review_status, 'Pending')} (`0 Lessons injected`)\n"
        f"- **Findings summary:** {b} blocking, {nb} non-blocking, {rf} refuted\n"
        f"- [{rk}] {c.review_label} completed\n"
        "- [x] Zero legacy HTML metadata comments (`fc/state` is single source of truth)"
    )

    def _join(secs: list[tuple[str, str]]) -> str:
        return (
            _scrub("\n\n".join(f"## {t}\n\n{_strip_comments(x)}" for t, x in secs).strip()) + "\n"
        )

    secs = [
        ("Summary (ELI5)", f"{eli5}\n\n{meta}"),
        ("Problem & Why", prob_body),
        ("What Changed", _changed_md(max_files)),
        ("Visual Proof", visual),
        ("Verification & Testing", verify_body),
        ("Performance", perf),
        ("Risk & Rollback", risk_body),
        ("Review & Checklist", review_body),
    ]
    if len((out := _join(secs)).encode()) <= max_bytes:
        return out
    for flim, mlim, hi in ((10, 20, True), (3, 10, not is_promo), (0, 5, False)):
        secs[2] = ("What Changed", _changed_md(flim, mlim, hi))
        if len((out := _join(secs)).encode()) <= max_bytes:
            return out
    overhead = sum(len(f"## {t}\n\n\n\n".encode()) for t, _ in secs) + 32
    avail, sizes = max(512, max_bytes - overhead), [len(x.encode()) for _, x in secs]
    total = max(1, sum(sizes))
    secs = [
        (t, _trunc(x, max(96, avail * sz // total))) for (t, x), sz in zip(secs, sizes, strict=True)
    ]
    if len((out := _join(secs)).encode()) <= max_bytes:
        return out
    return _join([(t, _trunc(x, max(64, (max_bytes - overhead) // len(secs)))) for t, x in secs])


def render_structured_pr_body(
    spec: SpecContract, *, ctx: PrReportContext | None = None, config: PrReportConfig | None = None
) -> str:
    """Render an autonomous single-Spec PR body (structured by default, minimal opt-out)."""
    if getattr(config, "format", "structured") == "minimal":
        k = getattr(spec.kind, "value", str(spec.kind))
        msg = f"Autonomous Pull Request for **{spec.id}** (`{k}`).\n\n"
        return _scrub(f"{msg}Target branch: `{spec.target_branch}`\n")
    return _render_report(spec, ctx=ctx, config=config, is_promo=False)


def render_promotion_pr_body_structured(
    spec: SpecContract,
    merged_members: Sequence[SpecContract],
    *,
    member_rows: Sequence[PromotionMemberRow] = (),
    ctx: PrReportContext | None = None,
    config: PrReportConfig | None = None,
) -> str:
    """Render a consolidated Promotion PR body with `Included Specs` table embedded."""
    if getattr(config, "format", "structured") == "minimal":
        table = _specs_table(merged_members, member_rows, spec.promote_from)
        hdr = f"Consolidated Promotion Pull Request for **{spec.id}**: `{spec.promote_from}`"
        return _scrub(f"{hdr} -> `{spec.target_branch}`.\n\n{table}")
    return _render_report(
        spec, ctx=ctx, config=config, is_promo=True, members=merged_members, rows=member_rows
    )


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
