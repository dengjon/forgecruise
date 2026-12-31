"""Repository hygiene tests: OpenAPI sync, showcase purity, link checks, and zero legacy tags."""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import sys
from pathlib import Path

import yaml
from forgecruise.config import DEPRECATED_REVIEW_POLICY_KEYS

REPO_ROOT = Path(__file__).resolve().parents[2]

MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
HTML_ASSET_RE = re.compile(r"""(?:src|srcset|href)=["']([^"']+)["']""")
FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*([^\s`~]*)[^`]*$")
BACKTICK_CODE_RE = re.compile(r"`([^`]+)`")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

RETIRED_GHOST_SYMBOLS: tuple[str, ...] = (
    "partition_diff_shards",
    "detect_dot_typo_roots",
    "dot_typo_roots",
)
DEPRECATION_NOTE_RE = re.compile(
    r"\b(?:deprecated|retired|ignored|removed|legacy|compatibility)\b|已废弃|弃用|已移除|退役",
    re.IGNORECASE,
)

LEGACY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("PlanFerry", re.compile(r"PlanFerry", re.IGNORECASE)),
    ("/v1/", re.compile(r"/v1/")),
    ("0.5 Alpha", re.compile(r"0\.5\s*Alpha", re.IGNORECASE)),
    ("policy-v1", re.compile(r"policy-v1", re.IGNORECASE)),
    ("policy-v2", re.compile(r"policy-v2", re.IGNORECASE)),
    ("R01-R18", re.compile(r"\bR(?:0[1-9]|1[0-8])\b")),
    ("T01-T18", re.compile(r"\bT(?:0[1-9]|1[0-8])[ab]?\b")),
    ("S0-S5", re.compile(r"\bS[0-5]\b")),
    ("M1-M8", re.compile(r"\bM[1-8]\b")),
    ("D1-D8", re.compile(r"\bD[1-8]\b")),
    ("C01-C06", re.compile(r"\bC0[1-6]\b")),
]

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("GitHub PAT", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("OpenAI secret key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{32,}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("PEM private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]


def test_openapi_schema_matches_generated_typescript_definitions(tmp_path: Path) -> None:
    schema_file = REPO_ROOT / "web" / "src" / "api" / "schema.d.ts"
    assert schema_file.is_file(), "Missing web/src/api/schema.d.ts"

    openapi_json = tmp_path / "openapi.json"
    generated_ts = tmp_path / "schema.d.ts"

    export_script = REPO_ROOT / "web" / "scripts" / "export_openapi.py"
    subprocess.run(
        [sys.executable, str(export_script), "--out", str(openapi_json)],
        cwd=REPO_ROOT,
        check=True,
    )

    npx_bin = shutil.which("npx")
    assert npx_bin is not None, "npx is required to verify OpenAPI TypeScript generation"
    subprocess.run(
        [
            npx_bin,
            "--prefix",
            str(REPO_ROOT / "web"),
            "openapi-typescript",
            str(openapi_json),
            "-o",
            str(generated_ts),
        ],
        cwd=REPO_ROOT / "web",
        check=True,
        capture_output=True,
        text=True,
    )

    expected = schema_file.read_text(encoding="utf-8")
    actual = generated_ts.read_text(encoding="utf-8")
    assert actual == expected, (
        "web/src/api/schema.d.ts is out of sync with FastAPI OpenAPI schema. "
        "Run `(cd web && npm run generate)`."
    )


def test_offline_showcase_html_is_self_contained_with_zero_external_urls() -> None:
    assert not (REPO_ROOT / "human").exists(), (
        "Legacy human/ directory should be consolidated into docs/"
    )
    showcase = REPO_ROOT / "docs" / "showcase.html"
    assert showcase.is_file(), "Missing docs/showcase.html"

    size_bytes = showcase.stat().st_size
    assert size_bytes < 250 * 1024, f"showcase.html exceeds 250 KB ({size_bytes} bytes)"

    raw = showcase.read_text(encoding="utf-8")
    lower = raw.lower()
    assert "<!doctype html>" in lower
    assert "</html>" in lower
    assert "data-theme" in raw
    assert "<svg" in lower, "Expected vector architecture diagrams in docs/showcase.html"
    assert CJK_RE.search(raw), "Expected Chinese content in docs/showcase.html"

    # Zero external http:// or https:// references anywhere in showcase.html
    assert "http://" not in lower, "External http:// URL found in air-gapped docs/showcase.html"
    assert "https://" not in lower, "External https:// URL found in air-gapped docs/showcase.html"

    for required_tab in ("tab-sandbox", "tab-arch", "tab-matrix", "tab-harness"):
        assert required_tab in raw, f"Missing interactive module {required_tab} in showcase.html"


def test_bilingual_doc_separation_and_markdown_links_resolve() -> None:
    english_docs = [REPO_ROOT / "README.md", *sorted((REPO_ROOT / "docs").glob("*.md"))]
    chinese_docs = sorted((REPO_ROOT / "docs" / "zh").glob("*.md"))

    assert len(english_docs) == 7, "Expected README.md + 6 docs/*.md files"
    assert len(chinese_docs) == 4, "Expected 4 docs/zh/*.md files"

    for en_file in english_docs:
        text = en_file.read_text(encoding="utf-8")
        assert not CJK_RE.search(text), f"Found non-English CJK characters in {en_file}"

    for zh_file in chinese_docs:
        text = zh_file.read_text(encoding="utf-8")
        assert CJK_RE.search(text), f"Expected Chinese prose in {zh_file}"

    for md_file in [*english_docs, *chinese_docs]:
        stripped = FENCED_CODE_RE.sub("", md_file.read_text(encoding="utf-8"))
        targets = [m.group(1).strip() for m in MD_LINK_RE.finditer(stripped)]
        targets.extend(m.group(1).strip() for m in HTML_ASSET_RE.finditer(stripped))
        for raw_target in targets:
            if not raw_target or raw_target.startswith(("#", "http://", "https://", "mailto:")):
                continue
            path_part = raw_target.split("#", 1)[0].strip()
            if not path_part:
                continue
            resolved = (md_file.parent / path_part).resolve()
            package_init = (
                resolved.with_suffix("") / "__init__.py" if resolved.suffix == ".py" else None
            )
            assert resolved.exists() or (package_init is not None and package_init.is_file()), (
                f"Broken relative link {raw_target!r} in {md_file.relative_to(REPO_ROOT)}"
            )


def test_zero_legacy_identifiers_in_code_and_documentation() -> None:
    scan_targets: list[Path] = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "AGENTS.md",
        *sorted((REPO_ROOT / "docs").glob("*.md")),
        REPO_ROOT / "docs" / "showcase.html",
        *sorted((REPO_ROOT / "docs" / "zh").glob("*.md")),
        *sorted((REPO_ROOT / "docs" / "assets").glob("*.svg")),
        *sorted((REPO_ROOT / "forgecruise").rglob("*.py")),
        *sorted((REPO_ROOT / "web" / "src").rglob("*.ts")),
        *sorted((REPO_ROOT / "web" / "src").rglob("*.tsx")),
        *sorted((REPO_ROOT / "web" / "src").rglob("*.css")),
    ]

    for file_path in scan_targets:
        if not file_path.is_file():
            continue
        content = file_path.read_text(encoding="utf-8")
        rel = file_path.relative_to(REPO_ROOT)
        for label, pattern in LEGACY_PATTERNS:
            found = pattern.search(content)
            assert found is None, f"Legacy identifier {label} ({found.group(0)!r}) found in {rel}"


def test_zero_workstation_paths_or_secrets_in_tracked_files() -> None:
    proc = subprocess.run(
        ["/usr/bin/git", "ls-files"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    home_prefix = "/" + "home" + "/"

    assert not (REPO_ROOT / "draft").exists(), "Temporary draft/ directory must be removed"
    assert not (REPO_ROOT / ".forgecruise" / "config.yaml").exists(), (
        "Reusable engine repo must not commit instance-specific .forgecruise/config.yaml"
    )
    assert not (REPO_ROOT / "specs").exists(), (
        "Reusable engine repo must keep operational specs/ in an external control-plane repo"
    )

    for rel_line in proc.stdout.splitlines():
        rel_str = rel_line.strip()
        if not rel_str:
            continue
        file_path = REPO_ROOT / rel_str
        if not file_path.is_file():
            continue
        content = file_path.read_text(encoding="utf-8", errors="ignore")
        assert home_prefix not in content, f"Workstation path {home_prefix!r} leaked in {rel_str}"
        for label, pattern in SECRET_PATTERNS:
            assert pattern.search(content) is None, f"Potential {label} pattern found in {rel_str}"


def test_github_ci_workflow_yaml_is_valid() -> None:
    ci_file = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    assert ci_file.is_file(), "Missing .github/workflows/ci.yml"
    parsed = yaml.safe_load(ci_file.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    on_triggers = parsed.get("on") or parsed.get(True)
    assert isinstance(on_triggers, dict)
    assert {"push", "pull_request", "workflow_dispatch"} <= set(on_triggers.keys())
    assert "verify" in parsed.get("jobs", {})


def test_github_pr_template_and_description_workflow_are_valid() -> None:
    template_file = REPO_ROOT / ".github" / "pull_request_template.md"
    assert template_file.is_file(), "Missing .github/pull_request_template.md"
    template_text = template_file.read_text(encoding="utf-8")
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
        assert heading in template_text, f"Missing {heading!r} in PR template"

    workflow_file = REPO_ROOT / ".github" / "workflows" / "pr-description.yml"
    assert workflow_file.is_file(), "Missing .github/workflows/pr-description.yml"
    parsed = yaml.safe_load(workflow_file.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    on_triggers = parsed.get("on") or parsed.get(True)
    assert isinstance(on_triggers, dict)
    assert "pull_request" in on_triggers
    pr_cfg = on_triggers["pull_request"]
    assert isinstance(pr_cfg, dict)
    assert {"opened", "edited", "reopened"} <= set(pr_cfg.get("types", []))
    assert parsed.get("permissions") == {"contents": "read"}
    jobs = parsed.get("jobs", {})
    assert isinstance(jobs, dict) and jobs
    raw_yaml = workflow_file.read_text(encoding="utf-8")
    assert "forgecruise/pr_report.py --check" in raw_yaml
    assert "pip install" not in raw_yaml


def _resolve_ast_symbol(py_file: Path, symbol_path: str) -> bool:
    parts = symbol_path.split(".")
    if not parts or any(not part for part in parts):
        return False
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    body: list[ast.stmt] = tree.body
    for idx, part in enumerate(parts):
        found: ast.stmt | None = None
        for node in body:
            if (
                isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == part
            ):
                found = node
                break
            if isinstance(node, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == part for t in node.targets):
                    found = node
                    break
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == part
            ):
                found = node
                break
        if found is None:
            return False
        if idx < len(parts) - 1:
            if not isinstance(found, ast.ClassDef):
                return False
            body = found.body
    return True


def _extract_h2_section(markdown: str, heading: str) -> str:
    lines = markdown.splitlines()
    in_fence = False
    capturing = False
    captured: list[str] = []
    target = f"## {heading}"
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            if capturing:
                captured.append(line)
            continue
        if not in_fence and stripped == target:
            capturing = True
            continue
        if not in_fence and capturing and stripped.startswith("## "):
            break
        if capturing:
            captured.append(line)
    return "\n".join(captured)


def _parse_routing_table_rows(section_markdown: str) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    in_fence = False
    seen_header = False
    seen_separator = False
    for line in section_markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped.startswith("|") or not stripped.endswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) != 3:
            continue
        if not seen_header:
            seen_header = True
            continue
        if not seen_separator and all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
            seen_separator = True
            continue
        rows.append((cells[0], cells[1], cells[2]))
    return rows


def _find_active_deprecated_review_policy_hits(content: str) -> list[str]:
    hits: list[str] = []
    deprecated_keys = sorted(DEPRECATED_REVIEW_POLICY_KEYS)

    fence_delim: str | None = None
    fence_lang = ""
    for line in content.splitlines():
        stripped = line.strip()
        if fence_delim is None:
            open_match = FENCE_OPEN_RE.match(line)
            if open_match:
                fence_delim = open_match.group(1)
                fence_lang = open_match.group(2).lower()
                continue
        else:
            if stripped and set(stripped) == {fence_delim[0]} and len(stripped) >= len(fence_delim):
                fence_delim = None
                fence_lang = ""
                continue
            if fence_lang in {"", "yaml", "yml"}:
                lstripped = line.lstrip()
                if not lstripped or lstripped.startswith("#"):
                    continue
                if DEPRECATION_NOTE_RE.search(line):
                    continue
                for key in deprecated_keys:
                    if re.match(rf"^(?:-\s+)?{re.escape(key)}\s*:", lstripped):
                        hits.append(f"yaml:{key}")
            continue

        if DEPRECATION_NOTE_RE.search(line):
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            for key in deprecated_keys:
                if re.search(rf"\b{re.escape(key)}\b", stripped):
                    hits.append(f"table:{key}")
            continue
        for key in deprecated_keys:
            if re.search(rf"\b{re.escape(key)}\b", line):
                hits.append(f"prose:{key}")
    return hits


def test_architecture_task_to_symbol_routing_table_resolves() -> None:
    agents_text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "docs/architecture.md#task-to-symbol-routing" in agents_text, (
        "AGENTS.md must link on-demand to docs/architecture.md#task-to-symbol-routing"
    )
    zh_map_text = (REPO_ROOT / "docs" / "zh" / "codebase-map.md").read_text(encoding="utf-8")
    assert "../architecture.md#task-to-symbol-routing" in zh_map_text, (
        "docs/zh/codebase-map.md must cross-link to ../architecture.md#task-to-symbol-routing"
    )

    arch_text = (REPO_ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
    section = _extract_h2_section(arch_text, "Task-to-Symbol Routing")
    assert section.strip(), "Missing ## Task-to-Symbol Routing section in docs/architecture.md"

    rows = _parse_routing_table_rows(section)
    assert rows, "## Task-to-Symbol Routing table in docs/architecture.md must not be empty"

    for subsystem, entry_cell, tests_cell in rows:
        entry_refs = BACKTICK_CODE_RE.findall(entry_cell)
        test_refs = BACKTICK_CODE_RE.findall(tests_cell)
        assert entry_refs, f"Routing row {subsystem!r} has no backticked entry symbols"
        assert test_refs, f"Routing row {subsystem!r} has no backticked test paths"

        for ref in [*entry_refs, *test_refs]:
            if "::" in ref:
                rel_path, symbol_path = ref.split("::", 1)
                target_file = REPO_ROOT / rel_path
                assert rel_path.endswith(".py") and target_file.is_file(), (
                    f"Routing entry {ref!r} in row {subsystem!r} points to missing Python file"
                )
                assert _resolve_ast_symbol(target_file, symbol_path), (
                    f"Routing symbol {ref!r} in row {subsystem!r} does not resolve via ast.parse"
                )
            else:
                target_path = REPO_ROOT / ref
                assert target_path.exists(), (
                    f"Routing path {ref!r} in row {subsystem!r} does not exist"
                )


def test_docs_have_no_retired_ghost_symbols_or_active_deprecated_review_policy_keys() -> None:
    tracked_docs = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "AGENTS.md",
        *sorted((REPO_ROOT / "docs").glob("*.md")),
        *sorted((REPO_ROOT / "docs" / "zh").glob("*.md")),
    ]

    extending_text = (REPO_ROOT / "docs" / "extending.md").read_text(encoding="utf-8")
    assert "forgecruise.workspace" in extending_text
    assert "forgecruise/workspace.py" not in extending_text

    for wf_doc in (
        REPO_ROOT / "docs" / "workflow.md",
        REPO_ROOT / "docs" / "zh" / "workflow-guide.md",
    ):
        wf_text = wf_doc.read_text(encoding="utf-8")
        assert "git -c core.hooksPath=/dev/null ls-tree" in wf_text, (
            f"Missing pinned-SHA git ls-tree lookup recipe in {wf_doc.relative_to(REPO_ROOT)}"
        )
        assert "git -c core.hooksPath=/dev/null grep" in wf_text, (
            f"Missing pinned-SHA git grep lookup recipe in {wf_doc.relative_to(REPO_ROOT)}"
        )

    for doc_path in tracked_docs:
        content = doc_path.read_text(encoding="utf-8")
        rel = doc_path.relative_to(REPO_ROOT)

        for ghost in RETIRED_GHOST_SYMBOLS:
            assert re.search(rf"\b{re.escape(ghost)}\b", content) is None, (
                f"Retired ghost symbol {ghost!r} still appears in {rel}"
            )

        deprecated_hits = _find_active_deprecated_review_policy_hits(content)
        assert not deprecated_hits, (
            f"Active deprecated review_policy key(s) {deprecated_hits} found in {rel}"
        )

    # Sanity-check detectors so deprecation notes do not false-positive while active usage fails,
    # including multi-fence documents where non-YAML blocks precede YAML/untagged blocks.
    assert not _find_active_deprecated_review_policy_hits(
        "Deprecated key `shard_large_diffs` is ignored for backward compatibility.\n"
        "| `shard_large_diffs` | retired | Deprecated and ignored. |\n"
    )
    assert _find_active_deprecated_review_policy_hits(
        "```bash\necho hello\n```\n\n"
        "```yaml\nreview_policy:\n  shard_large_diffs: true\n```\n\n"
        "```text\nplain block\n```\n\n"
        "```\nreview_policy:\n  max_review_shards: 6\n```\n"
    ) == ["yaml:shard_large_diffs", "yaml:max_review_shards"]
    cli_doc = (REPO_ROOT / "docs" / "cli-and-config.md").read_text(encoding="utf-8")
    mutated_cli_doc = cli_doc.replace(
        "review_policy:\n  scope_policy: frozen_delta",
        "review_policy:\n  shard_large_diffs: true\n  scope_policy: frozen_delta",
        1,
    )
    assert mutated_cli_doc != cli_doc
    assert _find_active_deprecated_review_policy_hits(mutated_cli_doc) == ["yaml:shard_large_diffs"]
    assert _find_active_deprecated_review_policy_hits(
        "| `shard_large_diffs` | `true` | Splits large diffs. |\n"
    ) == ["table:shard_large_diffs"]
    assert not _resolve_ast_symbol(
        REPO_ROOT / "forgecruise" / "review.py", "ReviewOrchestrator.nonexistent_method"
    )
