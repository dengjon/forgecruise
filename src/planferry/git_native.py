"""Git-native YAML and Markdown (YAML frontmatter) plan bidirectional sync (D7)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from planferry.errors import ValidationError
from planferry.models import (
    BudgetLimits,
    Clause,
    Plan,
    PlanDependency,
    PlanDraft,
)


def _draft_to_ordered_dict(plan: Plan) -> dict[str, Any]:
    """Produce a canonical ordered dictionary for clean Git diffs."""
    d = plan.draft
    return {
        "schema": 1,
        "plan_id": plan.plan_id,
        "project_id": plan.project_id,
        "author": plan.author,
        "etag": plan.etag,
        "title": d.title,
        "summary": d.summary,
        "target_branch": d.target_branch,
        "designated_acceptor": d.designated_acceptor,
        "policy_version": d.policy_version,
        "verifier_version": d.verifier_version,
        "non_goals": list(d.non_goals),
        "inputs_outputs": list(d.inputs_outputs),
        "risks": list(d.risks),
        "protected_paths": list(d.protected_paths),
        "verify_commands": list(d.verify_commands),
        "dependencies": [dep.model_dump(mode="json") for dep in d.dependencies],
        "budget_limits": d.budget_limits.model_dump(mode="json"),
        "clauses": [c.model_dump(mode="json") for c in d.clauses],
    }


def serialize_plan_yaml(plan: Plan) -> str:
    """Export a Plan to canonical YAML text."""
    payload = _draft_to_ordered_dict(plan)
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, width=100)


def serialize_plan_markdown(plan: Plan) -> str:
    """Export a Plan to Markdown with canonical YAML frontmatter."""
    meta = _draft_to_ordered_dict(plan)
    frontmatter = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=100).strip()
    lines = [
        "---",
        frontmatter,
        "---",
        "",
        f"# {plan.draft.title}",
        "",
    ]
    if plan.draft.summary:
        lines.extend([plan.draft.summary, ""])
    lines.append("## Clauses")
    lines.append("")
    for clause in plan.draft.clauses:
        lines.append(f"### {clause.clause_id}: {clause.title}")
        if clause.description:
            lines.append(clause.description)
        for criterion in clause.acceptance_criteria:
            lines.append(f"- {criterion}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _parse_frontmatter(text: str) -> dict[str, Any]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValidationError("Markdown plan file must start with YAML frontmatter '---'")
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise ValidationError("Unterminated YAML frontmatter in Markdown plan file")
    frontmatter_str = "\n".join(lines[1:end_idx])
    data = yaml.safe_load(frontmatter_str)
    if not isinstance(data, dict):
        raise ValidationError("Plan frontmatter must parse to a YAML mapping")
    return data


def parse_plan_document(
    content: str,
    *,
    fmt: str = "yaml",
) -> tuple[str, str | None, str | None, PlanDraft]:
    """Parse a YAML or Markdown plan file into (plan_id, author, etag, PlanDraft)."""
    fmt_lower = fmt.lower()
    if fmt_lower in ("md", "markdown"):
        raw = _parse_frontmatter(content)
    elif fmt_lower in ("yaml", "yml"):
        raw = yaml.safe_load(content)
        if not isinstance(raw, dict):
            raise ValidationError("YAML plan file must parse to a mapping")
    else:
        raise ValidationError(f"Unsupported plan file format: {fmt!r}")

    plan_id = raw.get("plan_id")
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise ValidationError("Plan file missing required string 'plan_id'")
    title = raw.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValidationError("Plan file missing required string 'title'")

    try:
        clauses = [Clause.model_validate(c) for c in raw.get("clauses", [])]
        dependencies = [PlanDependency.model_validate(d) for d in raw.get("dependencies", [])]
        budget_limits = (
            BudgetLimits.model_validate(raw["budget_limits"])
            if raw.get("budget_limits") is not None
            else BudgetLimits()
        )
        draft = PlanDraft(
            title=title,
            summary=raw.get("summary", ""),
            non_goals=list(raw.get("non_goals", [])),
            inputs_outputs=list(raw.get("inputs_outputs", [])),
            risks=list(raw.get("risks", [])),
            clauses=clauses,
            protected_paths=list(raw.get("protected_paths", ["tests/", ".github/", ".planferry/"])),
            verify_commands=list(raw.get("verify_commands", ["pytest"])),
            verifier_version=str(raw.get("verifier_version", "v1")),
            dependencies=dependencies,
            budget_limits=budget_limits,
            target_branch=str(raw.get("target_branch", "main")),
            designated_acceptor=raw.get("designated_acceptor"),
            policy_version=str(raw.get("policy_version", "policy-v1")),
        )
    except Exception as exc:
        raise ValidationError(f"Invalid plan structure: {exc}") from exc

    author = raw.get("author")
    etag = raw.get("etag")
    return plan_id.strip(), author, etag, draft


def export_plan_file(plan: Plan, path: str | Path) -> Path:
    """Write a Plan to disk in YAML or Markdown format based on extension."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    suffix = target.suffix.lower()
    if suffix == ".md":
        content = serialize_plan_markdown(plan)
    elif suffix in (".yaml", ".yml"):
        content = serialize_plan_yaml(plan)
    else:
        raise ValidationError(f"Unsupported plan file extension: {suffix!r}")
    target.write_text(content, encoding="utf-8")
    return target


def import_plan_file(path: str | Path) -> tuple[str, str | None, str | None, PlanDraft]:
    """Read and parse a Git-native YAML or Markdown plan file."""
    target = Path(path)
    if not target.exists():
        raise ValidationError(f"Plan file not found: {target}")
    suffix = target.suffix.lower().lstrip(".")
    content = target.read_text(encoding="utf-8")
    return parse_plan_document(content, fmt=suffix)
