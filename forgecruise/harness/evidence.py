"""Deterministic log excerpts, failure highlights, diff stats, and human Evidence Brief."""

from __future__ import annotations

import fnmatch
import re

from forgecruise.models import (
    EvidenceBrief,
    FileDiffStat,
    FindingDisposition,
    NeedsHumanGate,
    ReviewFinding,
    RiskAuditItem,
    RunRecord,
    SpecContract,
    StepKind,
    StepStatus,
    StructuralDiff,
    TimelineStep,
)

_HIGHLIGHT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*FAILED\b"),
    re.compile(r"^\s*ERROR\b"),
    re.compile(r"^\s*FAIL\b"),
    re.compile(r"\bAssertionError\b"),
    re.compile(r"\b(?:SyntaxError|ImportError|ModuleNotFoundError|TypeError|ValueError)\b"),
    re.compile(r"\bTraceback \(most recent call last\)"),
    re.compile(r"\berror:\s+", re.IGNORECASE),
    re.compile(r"exit(?:_code)?=\d+", re.IGNORECASE),
    re.compile(r"timed?\s+out", re.IGNORECASE),
)
_EXIT_CODE_RE = re.compile(r"\bexit(?:_code)?[=\s:]+(\d+)\b", re.IGNORECASE)
_DIFF_GIT_QUOTED_RE = re.compile(r'^diff --git "a/((?:\\.|[^"\\])*)" "b/((?:\\.|[^"\\])*)"$')
_DIFF_GIT_UNQUOTED_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_HIGH_RISK_CATEGORIES: frozenset[str] = frozenset({"security", "boundary", "correctness"})


def smart_excerpt(
    text: str,
    *,
    head_chars: int = 600,
    tail_chars: int = 1800,
) -> str:
    """Preserve both leading context and trailing failure details when truncating logs."""
    cleaned = text.strip()
    max_total = max(head_chars, 0) + max(tail_chars, 0)
    if max_total <= 0 or len(cleaned) <= max_total:
        return cleaned

    head = cleaned[:head_chars].rstrip() if head_chars > 0 else ""
    tail = cleaned[-tail_chars:].lstrip() if tail_chars > 0 else ""
    omitted_start = len(head)
    omitted_end = len(cleaned) - len(tail)
    omitted_slice = cleaned[omitted_start:omitted_end]
    omitted_chars = max(len(omitted_slice), 0)
    omitted_lines = omitted_slice.count("\n")

    marker = f"... [{omitted_chars} chars / {omitted_lines} lines omitted] ..."
    parts = [part for part in (head, marker, tail) if part]
    return "\n".join(parts)


def extract_failure_highlights(text: str, *, max_items: int = 8) -> list[str]:
    """Deterministically extract high-signal error/assertion lines from command output."""
    if not text or not text.strip() or max_items <= 0:
        return []

    matches: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = " ".join(raw_line.strip().split())
        if not line:
            continue
        if any(pattern.search(line) for pattern in _HIGHLIGHT_PATTERNS):
            bounded = line if len(line) <= 200 else f"{line[:197].rstrip()}..."
            if bounded not in seen:
                seen.add(bounded)
                matches.append(bounded)

    if len(matches) <= max_items:
        return matches
    # Prefer tail-end failure assertions where test runners print final causes
    return matches[-max_items:]


def _normalize_rel_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _match_path_rule(rel_path: str, rule: str) -> bool:
    norm_path = _normalize_rel_path(rel_path)
    norm_rule = _normalize_rel_path(rule)
    if not norm_path or not norm_rule:
        return False
    if any(ch in norm_rule for ch in "*?[]"):
        return fnmatch.fnmatch(norm_path, norm_rule)
    if norm_rule.endswith("/"):
        return norm_path.startswith(norm_rule)
    return norm_path == norm_rule or norm_path.startswith(f"{norm_rule}/")


def classify_path_layer(path: str) -> str:
    """Classify a repo-relative path into an architectural layer label."""
    norm = _normalize_rel_path(path)
    if not norm:
        return "other"

    parts = norm.split("/")
    if parts[0] == "forgecruise":
        if len(parts) == 2:
            stem = parts[1].removesuffix(".py")
            if stem in {"models", "ports"}:
                return "foundation"
            if stem in {"engine", "scheduler", "workspace_daemon", "repos"}:
                return "engine"
            if stem in {"review"}:
                return "review"
            if stem in {"workspace"}:
                return "sandbox"
            if stem in {"store", "specs", "config", "handoff"}:
                return "state"
            return "core"
        sub = parts[1]
        if sub in {"engine", "review", "harness", "hosts", "runners", "ade", "api", "cli", "store"}:
            return sub
        if sub == "config":
            return "state"
        return sub

    if parts[0] == "web":
        return "web"
    if parts[0] == "tests":
        return "tests"
    if parts[0] == "docs" or norm.endswith(".md"):
        return "docs"
    if parts[0].startswith("."):
        return "config"
    if len(parts) == 1:
        return "root"
    return parts[0]


def parse_unified_diff_stats(diff_text: str) -> list[FileDiffStat]:
    """Parse per-file additions/deletions/status from a unified Git diff fallback."""
    if not diff_text or not diff_text.strip():
        return []

    stats: list[FileDiffStat] = []
    current_path: str | None = None
    current_status: str = "modified"
    additions = 0
    deletions = 0

    def _flush() -> None:
        nonlocal current_path, current_status, additions, deletions
        if current_path is not None:
            status_val: str = current_status
            if status_val not in {"added", "modified", "deleted", "renamed"}:
                status_val = "modified"
            stats.append(
                FileDiffStat(
                    path=current_path,
                    additions=additions,
                    deletions=deletions,
                    status=status_val,  # type: ignore[arg-type]
                    layer=classify_path_layer(current_path),
                )
            )
        current_path = None
        current_status = "modified"
        additions = 0
        deletions = 0

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            _flush()
            quoted = _DIFF_GIT_QUOTED_RE.match(raw_line)
            if quoted:
                path_b = quoted.group(2).replace('\\"', '"').replace("\\\\", "\\")
            else:
                unquoted = _DIFF_GIT_UNQUOTED_RE.match(raw_line)
                path_b = unquoted.group(2) if unquoted else ""
            current_path = _normalize_rel_path(path_b) or None
            continue
        if current_path is None:
            continue
        if raw_line.startswith("new file mode"):
            current_status = "added"
        elif raw_line.startswith("deleted file mode"):
            current_status = "deleted"
        elif raw_line.startswith("rename to "):
            current_status = "renamed"
            renamed = _normalize_rel_path(raw_line[len("rename to ") :].strip().strip('"'))
            if renamed:
                current_path = renamed
        elif raw_line.startswith("+") and not raw_line.startswith("+++ "):
            additions += 1
        elif raw_line.startswith("-") and not raw_line.startswith("--- "):
            deletions += 1

    _flush()
    return sorted(stats, key=lambda item: item.path)


def enrich_diff_stats(
    diff_stats: list[FileDiffStat],
    *,
    protected_paths: list[str] | None = None,
    allowed_paths: list[str] | None = None,
    authorized_protected_paths: list[str] | None = None,
) -> list[FileDiffStat]:
    """Annotate `FileDiffStat` entries with layer, protected status, and allowed-scope flag."""
    protected = list(protected_paths or [])
    allowed = list(allowed_paths or [])
    authorized = list(authorized_protected_paths or [])

    enriched: list[FileDiffStat] = []
    for item in diff_stats:
        norm = _normalize_rel_path(item.path)
        is_protected = any(_match_path_rule(norm, rule) for rule in protected)
        is_authorized_protected = any(_match_path_rule(norm, rule) for rule in authorized)
        if allowed:
            in_allowed = any(_match_path_rule(norm, rule) for rule in allowed)
            outside_allowed = not in_allowed and not is_authorized_protected
        else:
            outside_allowed = False
        enriched.append(
            item.model_copy(
                update={
                    "path": norm or item.path,
                    "layer": classify_path_layer(norm or item.path),
                    "is_protected": is_protected,
                    "outside_allowed": outside_allowed,
                }
            )
        )
    return sorted(enriched, key=lambda item: item.path)


def extract_spec_goal_and_criteria(body_markdown: str) -> tuple[str, list[str]]:
    """Extract concise goal text and acceptance criteria bullets from Spec Markdown body."""
    if not body_markdown or not body_markdown.strip():
        return "", []

    section: str | None = None
    goal_lines: list[str] = []
    criteria: list[str] = []

    for raw_line in body_markdown.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip().lower()
            if heading.startswith("goal"):
                section = "goal"
            elif "acceptance" in heading or "criteria" in heading:
                section = "criteria"
            else:
                section = None
            continue

        if not stripped:
            continue

        if section == "goal" and len(goal_lines) < 3:
            goal_lines.append(stripped)
        elif section == "criteria" and len(criteria) < 12 and stripped.startswith(("- ", "* ")):
            item = stripped[2:].strip()
            if item.startswith(("[ ] ", "[x] ", "[X] ")):
                item = item[4:].strip()
            if item:
                criteria.append(item)

    goal_text = " ".join(goal_lines)
    if len(goal_text) > 300:
        goal_text = f"{goal_text[:297].rstrip()}..."
    return goal_text, criteria


def _extract_exit_code(step: TimelineStep) -> int | None:
    if step.status == StepStatus.PASSED:
        return 0
    for text in (step.summary, step.output_excerpt):
        match = _EXIT_CODE_RE.search(text or "")
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                continue
    return None


def build_evidence_brief(
    *,
    spec: SpecContract | None,
    run: RunRecord,
    steps: list[TimelineStep],
    findings: list[ReviewFinding],
    diff_stats: list[FileDiffStat],
    protected_paths: list[str] | None = None,
    structural_diff: StructuralDiff | None = None,
) -> EvidenceBrief:
    """Build a deterministic human-review decision brief without hiding downgraded risks."""
    spec_title = spec.title if spec is not None else ""
    spec_goal, acceptance_criteria = (
        extract_spec_goal_and_criteria(spec.body_markdown) if spec is not None else ("", [])
    )

    resolved_stats = list(diff_stats)
    if not resolved_stats and run.changed_files:
        resolved_stats = [
            FileDiffStat(path=path, layer=classify_path_layer(path)) for path in run.changed_files
        ]
    if resolved_stats and (protected_paths or (spec is not None and spec.allowed_paths)):
        resolved_stats = enrich_diff_stats(
            resolved_stats,
            protected_paths=protected_paths,
            allowed_paths=spec.allowed_paths if spec is not None else None,
            authorized_protected_paths=(
                spec.authorized_protected_paths if spec is not None else None
            ),
        )

    path_steps = [step for step in steps if step.kind == StepKind.PATH_CHECK]
    path_boundary_passed: bool | None = None
    if path_steps:
        path_boundary_passed = path_steps[-1].status == StepStatus.PASSED
    elif run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION:
        path_boundary_passed = False

    verify_steps = [step for step in steps if step.kind == StepKind.VERIFY]
    verify_passed: bool | None = None
    verify_exit_code: int | None = None
    verify_highlights: list[str] = []
    if verify_steps:
        latest_verify = verify_steps[-1]
        if latest_verify.status in {StepStatus.PASSED, StepStatus.FAILED}:
            verify_passed = latest_verify.status == StepStatus.PASSED
            verify_exit_code = _extract_exit_code(latest_verify)
        if latest_verify.status == StepStatus.FAILED:
            verify_highlights = extract_failure_highlights(
                f"{latest_verify.summary}\n{latest_verify.output_excerpt}"
            )
    if not verify_highlights and run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED:
        verify_highlights = extract_failure_highlights(run.status_reason)

    latest_round = max((f.round_num for f in findings), default=0)
    blocking_findings_count = sum(
        1
        for f in findings
        if f.round_num == latest_round
        and f.severity.blocks_merge
        and f.disposition == FindingDisposition.ACTIVE
    )

    risk_audit_items: list[RiskAuditItem] = []
    downgraded_blocking_count = 0
    inconclusive_poc_count = 0

    for finding in findings:
        was_blocking = (
            finding.original_severity is not None and finding.original_severity.blocks_merge
        )
        if was_blocking and finding.disposition != FindingDisposition.ACTIVE:
            downgraded_blocking_count += 1
            cat = finding.category.strip().lower()
            sev: str = "high" if cat in _HIGH_RISK_CATEGORIES else "medium"
            reason = finding.disposition_reason.strip() or finding.detail.strip()
            risk_audit_items.append(
                RiskAuditItem(
                    kind="downgraded_blocker",
                    severity=sev,  # type: ignore[arg-type]
                    title=finding.title,
                    detail=reason,
                    file_path=finding.file_path,
                    finding_id=finding.id,
                    original_severity=finding.original_severity,
                    disposition=finding.disposition,
                    poc_status=finding.poc_status,
                )
            )
        if finding.poc_status == "inconclusive":
            inconclusive_poc_count += 1
            risk_audit_items.append(
                RiskAuditItem(
                    kind="inconclusive_poc",
                    severity="high",
                    title=f"Inconclusive PoC: {finding.title}",
                    detail=finding.disposition_reason.strip() or finding.detail.strip(),
                    file_path=finding.file_path,
                    finding_id=finding.id,
                    original_severity=finding.original_severity or finding.severity,
                    disposition=finding.disposition,
                    poc_status="inconclusive",
                )
            )

    outside_files = [item.path for item in resolved_stats if item.outside_allowed]
    if path_boundary_passed is False or outside_files:
        risk_audit_items.append(
            RiskAuditItem(
                kind="path_violation",
                severity="high",
                title="Path boundary violation detected",
                detail=(
                    f"Files outside allowed scope: {', '.join(outside_files[:6])}"
                    if outside_files
                    else run.status_reason or "Unauthorized path modification"
                ),
                file_path=outside_files[0] if outside_files else None,
            )
        )

    protected_touched = [item.path for item in resolved_stats if item.is_protected]
    if protected_touched:
        risk_audit_items.append(
            RiskAuditItem(
                kind="protected_path_touched",
                severity="medium",
                title=f"Protected paths modified ({len(protected_touched)} file(s))",
                detail=", ".join(protected_touched[:8]),
                file_path=protected_touched[0],
            )
        )

    if verify_passed is False:
        risk_audit_items.append(
            RiskAuditItem(
                kind="verify_failed",
                severity="high",
                title=(
                    f"Verification failed (exit={verify_exit_code})"
                    if verify_exit_code is not None
                    else "Verification failed"
                ),
                detail="; ".join(verify_highlights[:3]) if verify_highlights else run.status_reason,
            )
        )

    if structural_diff is not None:
        blast = structural_diff.blast_radius
        if blast.architecture_drift_edges > 0:
            drift_edges = [
                f"{edge.source} -> {edge.target}"
                for edge in structural_diff.dependency_changes
                if edge.change_type == "added" and edge.is_architecture_drift
            ]
            risk_audit_items.append(
                RiskAuditItem(
                    kind="architecture_drift",
                    severity="high",
                    title=(
                        f"Architecture layer drift detected "
                        f"({blast.architecture_drift_edges} edge(s))"
                    ),
                    detail=", ".join(drift_edges[:6]),
                )
            )
        if blast.risk_level == "high":
            upstream_preview = ", ".join(blast.impacted_upstream_modules[:6])
            risk_audit_items.append(
                RiskAuditItem(
                    kind="high_blast_radius",
                    severity="high",
                    title=(
                        f"High blast radius ({len(blast.impacted_upstream_modules)} upstream "
                        f"module(s), {blast.public_signature_changes} public signature change(s))"
                    ),
                    detail=upstream_preview or ", ".join(blast.direct_modules[:6]),
                )
            )

    total_additions = sum(item.additions for item in resolved_stats)
    total_deletions = sum(item.deletions for item in resolved_stats)
    changed_layers = sorted({item.layer for item in resolved_stats if item.layer})
    total_churn = total_additions + total_deletions

    has_high_audit = any(item.severity == "high" for item in risk_audit_items)
    has_medium_audit = any(item.severity == "medium" for item in risk_audit_items)
    if (
        has_high_audit
        or blocking_findings_count > 0
        or run.needs_human_gate
        in {NeedsHumanGate.PATH_BOUNDARY_VIOLATION, NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED}
        or total_churn >= 800
    ):
        risk_level: str = "high"
    elif (
        has_medium_audit
        or len(changed_layers) >= 3
        or total_churn >= 250
        or (structural_diff is not None and structural_diff.blast_radius.risk_level == "medium")
    ):
        risk_level = "medium"
    else:
        risk_level = "low"

    return EvidenceBrief(
        spec_id=run.spec_id,
        spec_title=spec_title,
        spec_goal=spec_goal,
        acceptance_criteria=acceptance_criteria,
        risk_level=risk_level,  # type: ignore[arg-type]
        path_boundary_passed=path_boundary_passed,
        verify_passed=verify_passed,
        verify_exit_code=verify_exit_code,
        verify_highlights=verify_highlights,
        blocking_findings_count=blocking_findings_count,
        downgraded_blocking_count=downgraded_blocking_count,
        inconclusive_poc_count=inconclusive_poc_count,
        total_additions=total_additions,
        total_deletions=total_deletions,
        changed_layers=changed_layers,
        risk_audit_items=risk_audit_items,
    )


def render_evidence_brief_markdown(
    brief: EvidenceBrief,
    diff_stats: list[FileDiffStat] | None = None,
    *,
    structural_diff: StructuralDiff | None = None,
) -> str:
    """Render a scannable, risk-transparent Markdown decision brief for Pull Requests."""
    stats = list(diff_stats or [])
    risk_badge = brief.risk_level.upper()
    path_label = (
        "PASSED"
        if brief.path_boundary_passed is True
        else ("FAILED" if brief.path_boundary_passed is False else "PENDING")
    )
    if brief.verify_passed is True:
        verify_label = (
            f"PASSED (exit={brief.verify_exit_code})"
            if brief.verify_exit_code is not None
            else "PASSED"
        )
    elif brief.verify_passed is False:
        verify_label = (
            f"FAILED (exit={brief.verify_exit_code})"
            if brief.verify_exit_code is not None
            else "FAILED"
        )
    else:
        verify_label = "PENDING"

    layers_label = ", ".join(f"`{layer}`" for layer in brief.changed_layers) or "-"
    lines: list[str] = []

    if brief.spec_goal or brief.acceptance_criteria:
        lines.append("### Intent & Acceptance Criteria")
        lines.append("")
        if brief.spec_goal:
            lines.append(brief.spec_goal)
            lines.append("")
        for criterion in brief.acceptance_criteria:
            lines.append(f"- [ ] {criterion}")
        if brief.acceptance_criteria:
            lines.append("")

    lines.extend(
        [
            "### Control-Plane Verification Truth",
            "",
            "| Signal | Status |",
            "| --- | --- |",
            f"| Risk Posture | **{risk_badge}** |",
            f"| Path Boundary Guard | {path_label} |",
            (
                f"| Independent Review (0 Lessons) | "
                f"{brief.blocking_findings_count} active blocking"
                f" · {brief.downgraded_blocking_count} downgraded"
                f" · {brief.inconclusive_poc_count} inconclusive PoC |"
            ),
            f"| Deterministic Verification | {verify_label} |",
            (
                f"| Change Footprint | `+{brief.total_additions} / -{brief.total_deletions}` "
                f"across {layers_label} |"
            ),
            "",
            "### Risk & Downgrade Audit",
            "",
        ]
    )

    if brief.risk_audit_items:
        for item in brief.risk_audit_items:
            loc = f" (`{item.file_path}`)" if item.file_path else ""
            transition = ""
            if item.original_severity and item.disposition:
                transition = f" [{item.original_severity.value} -> {item.disposition.value}]"
            detail = f" — {item.detail}" if item.detail else ""
            prefix = f"- **[{item.severity.upper()} · {item.kind}]**"
            lines.append(f"{prefix} {item.title}{loc}{transition}{detail}")
    else:
        lines.append("_No elevated risks or downgraded blocking findings recorded._")

    if brief.verify_highlights:
        lines.extend(["", "#### Verification Highlights", ""])
        for hl in brief.verify_highlights[:5]:
            lines.append(f"- `{hl.replace('`', '')}`")

    if structural_diff is not None and (
        structural_diff.symbol_changes
        or structural_diff.dependency_changes
        or structural_diff.blast_radius.impacted_upstream_modules
    ):
        blast = structural_diff.blast_radius
        lines.extend(
            [
                "",
                "### Architecture Impact & Blast Radius",
                "",
                (
                    f"- **Blast Risk**: `{blast.risk_level.upper()}` · "
                    f"**Direct Modules**: {len(blast.direct_modules)} · "
                    f"**Upstream Impacted (2-hop)**: {len(blast.impacted_upstream_modules)} "
                    f"(hop1={len(blast.impacted_depth_1)}, hop2={len(blast.impacted_depth_2)}) · "
                    f"**Public Sig Changes**: {blast.public_signature_changes} · "
                    f"**Drift Edges**: {blast.architecture_drift_edges}"
                ),
            ]
        )
        if blast.impacted_depth_1:
            preview = ", ".join(f"`{m}`" for m in blast.impacted_depth_1[:10])
            lines.append(f"- **Direct Upstream Callers (Hop 1)**: {preview}")
        if structural_diff.symbol_changes:
            lines.append(f"- **Symbol Changes ({len(structural_diff.symbol_changes)})**:")
            for sym in structural_diff.symbol_changes[:12]:
                sig_note = " *(signature changed)*" if sym.signature_changed else ""
                lines.append(
                    f"  - `{sym.change_type}` `{sym.symbol_kind}` `{sym.symbol_name}` "
                    f"in `{sym.file_path}`{sig_note}"
                )

    if stats:
        lines.extend(
            [
                "",
                f"### Changed Files by Layer ({len(stats)})",
                "",
                "| Layer | File | Status | Delta | Notes |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        ordered = sorted(
            stats,
            key=lambda item: (item.layer, -(item.additions + item.deletions), item.path),
        )
        for stat in ordered[:30]:
            notes: list[str] = []
            if stat.outside_allowed:
                notes.append("OUTSIDE_ALLOWED")
            if stat.is_protected:
                notes.append("protected")
            note_str = ", ".join(notes) if notes else "-"
            lines.append(
                f"| `{stat.layer}` | `{stat.path}` | `{stat.status}` "
                f"| `+{stat.additions}/-{stat.deletions}` | {note_str} |"
            )
        if len(ordered) > 30:
            lines.append(f"| ... | _+{len(ordered) - 30} more file(s)_ | - | - | - |")

    return "\n".join(lines).strip()
