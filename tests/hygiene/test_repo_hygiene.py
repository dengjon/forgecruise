"""Repository hygiene tests: OpenAPI sync, showcase purity, link checks, and zero legacy tags."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]

MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
HTML_ASSET_RE = re.compile(r"""(?:src|srcset|href)=["']([^"']+)["']""")
FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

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
