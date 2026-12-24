"""Tests for FIX-005: pinned diff manifest, tiered hunk sharding, and coverage gate."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import ReviewPolicyConfig, load_config
from forgecruise.engine.workflow import WorkflowEngine
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    DiffManifestEntry,
    NeedsHumanGate,
    ReviewCompletionStatus,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.review import (
    DiffRiskTier,
    ReviewOrchestrator,
    classify_diff_tier,
    compute_diff_coverage_report,
    merge_byte_intervals,
    plan_priority_diff_shards,
    split_file_diff_into_bounded_chunks,
    uncovered_byte_intervals,
)
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError


def _spec(
    *,
    spec_id: str = "FIX-005",
    allowed_paths: list[str] | None = None,
    authorized_protected_paths: list[str] | None = None,
) -> SpecContract:
    return SpecContract(
        id=spec_id,
        slug="manifest-sharding-coverage",
        title="Pinned manifest, tiered hunk sharding, and fail-closed coverage gate",
        kind=SpecKind.FIX,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=False,
        allowed_paths=allowed_paths if allowed_paths is not None else [],
        authorized_protected_paths=authorized_protected_paths or [],
        verify_cmd="true",
        body_markdown="## Goal\nEnsure Tier-1 diff coverage never silently truncates.\n",
    )


def _make_single_hunk_diff(path: str, *, line_count: int, line_prefix: str = "+line ") -> str:
    body = "".join(f"{line_prefix}{i:05d} {'x' * 72}\n" for i in range(line_count))
    return (
        f"diff --git a/{path} b/{path}\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1,{line_count} @@\n"
        f"{body}"
    )


def _make_multi_hunk_diff(path: str, *, hunk_count: int, lines_per_hunk: int = 80) -> str:
    parts = [
        f"diff --git a/{path} b/{path}\n",
        "index 1111111..2222222 100644\n",
        f"--- a/{path}\n",
        f"+++ b/{path}\n",
    ]
    for h in range(hunk_count):
        start = h * 1000 + 1
        parts.append(f"@@ -{start},1 +{start},{lines_per_hunk} @@ def section_{h}():\n")
        for ln in range(lines_per_hunk):
            parts.append(f"+    val_{h}_{ln} = '{'v' * 70}'\n")
    return "".join(parts)


# ---------------------------------------------------------------------------
# 1. Pinned Hook-Disabled `--no-renames -z` Diff Manifest
# ---------------------------------------------------------------------------


def test_pinned_diff_manifest_rename_delete_unicode_case_only_binary_and_working_tree(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, base_sha = sandbox.prepare_worktree("FIX-005", "fc/FIX-005-manifest", "main")
    try:
        (wt / "app" / "old_name.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        (wt / "app" / "to_delete.py").write_text("OBSOLETE = True\n", encoding="utf-8")
        (wt / "app" / "casefile.py").write_text("CASE = 1\n", encoding="utf-8")
        (wt / "app" / "run.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        sha1 = sandbox.commit_all(wt, "feat: baseline files")

        # Perform rename, deletion, case-only rename, Unicode path, executable mode, and binary
        (wt / "app" / "old_name.py").rename(wt / "app" / "new_name.py")
        (wt / "app" / "to_delete.py").unlink()
        (wt / "app" / "casefile.py").rename(wt / "app" / "CaseFile.py")
        (wt / "app" / "run.sh").chmod(0o755)
        unicode_file = wt / "app" / "模块" / "café 数据.py"
        unicode_file.parent.mkdir(parents=True, exist_ok=True)
        unicode_file.write_text("TITLE = '中文 🚀'\n", encoding="utf-8")
        (wt / "app" / "blob.bin").write_bytes(b"\x00\x01\x02\xff" * 64)
        sha2 = sandbox.commit_all(wt, "feat: rename delete unicode case binary")

        manifest = sandbox.get_diff_manifest(wt, sha1, sha2)
        by_path = {entry.path: entry for entry in manifest}

        # Rename preserves BOTH deleted old path and added new path under --no-renames
        assert by_path["app/old_name.py"].change_kind == "D"
        assert by_path["app/new_name.py"].change_kind == "A"
        # Deletion preserves old_mode -> 000000
        assert by_path["app/to_delete.py"].change_kind == "D"
        assert by_path["app/to_delete.py"].old_mode == "100644"
        assert by_path["app/to_delete.py"].new_mode == "000000"
        # Case-only rename keeps both exact-case paths distinct
        assert by_path["app/casefile.py"].change_kind == "D"
        assert by_path["app/CaseFile.py"].change_kind == "A"
        # Mode change recorded accurately
        assert by_path["app/run.sh"].change_kind == "M"
        assert by_path["app/run.sh"].old_mode == "100644"
        assert by_path["app/run.sh"].new_mode == "100755"
        # Unicode path preserved unquoted via -c core.quotePath=false -z
        assert "app/模块/café 数据.py" in by_path
        assert by_path["app/模块/café 数据.py"].is_binary is False
        assert by_path["app/模块/café 数据.py"].byte_size > 0
        # Binary file detected cleanly
        assert by_path["app/blob.bin"].is_binary is True
        assert by_path["app/blob.bin"].byte_size > 0

        # Working-tree mode (`to_sha=None`) reflects uncommitted modifications too
        (wt / "app" / "new_name.py").write_text(
            "def greet():\n    return 'working tree edit'\n", encoding="utf-8"
        )
        wt_manifest = sandbox.get_diff_manifest(wt, sha2, None)
        assert [e.path for e in wt_manifest] == ["app/new_name.py"]
        assert wt_manifest[0].change_kind == "M"
        assert wt_manifest[0].byte_size > 0

        # Option-injection refs fail closed
        with pytest.raises(WorkspaceError):
            sandbox.get_diff_manifest(wt, "--stat", sha2)
        with pytest.raises(WorkspaceError):
            sandbox.get_diff_manifest(wt, sha1, "--cached")
    finally:
        sandbox.cleanup_worktree(wt)


def test_manifest_reconciliation_handles_rename_chunks_and_fails_closed_on_mismatch() -> None:
    rename_diff = (
        "diff --git a/app/old.py b/app/new.py\n"
        "similarity index 100%\n"
        "rename from app/old.py\n"
        "rename to app/new.py\n"
    )
    no_renames_manifest = [
        DiffManifestEntry(
            path="app/old.py", change_kind="D", old_mode="100644", new_mode="000000", byte_size=80
        ),
        DiffManifestEntry(
            path="app/new.py", change_kind="A", old_mode="000000", new_mode="100644", byte_size=80
        ),
    ]
    reconciled = plan_priority_diff_shards(
        rename_diff,
        manifest=no_renames_manifest,
        max_shard_bytes=64 * 1024,
        max_inline_diff_bytes=128 * 1024,
        max_shards=4,
    )
    assert reconciled.inventory_mismatch_reason is None
    assert "app/new.py" in reconciled.eligible_files

    # Missing file in diff_text -> unexplained inventory mismatch fails closed!
    missing_manifest = [
        *no_renames_manifest,
        DiffManifestEntry(
            path="app/missing.py",
            change_kind="M",
            old_mode="100644",
            new_mode="100644",
            byte_size=120,
        ),
    ]
    mismatch = plan_priority_diff_shards(
        rename_diff,
        manifest=missing_manifest,
        max_shard_bytes=64 * 1024,
        max_inline_diff_bytes=128 * 1024,
        max_shards=4,
    )
    assert mismatch.inventory_mismatch_reason is not None
    assert "app/missing.py" in mismatch.inventory_mismatch_reason


# ---------------------------------------------------------------------------
# 2. Role-Aware Tier 1..4 Classification & Oversized File/Hunk/UTF-8 Chunking
# ---------------------------------------------------------------------------


def test_tier_classification_protects_control_surface_and_isolates_tier4_noise() -> None:
    # Tier 1: production code, CI/build/deploy, schema, migrations, harness controls
    for path in (
        "forgecruise/review.py",
        "pyproject.toml",
        "tests/conftest.py",
        "pytest.ini",
        "web/vitest.config.ts",
        "web/vite.config.ts",
        "web/src/api/schema.d.ts",
        ".github/workflows/ci.yml",
        "Dockerfile",
        "migrations/0003_add_index.sql",
        "api/openapi.yaml",
        "scripts/release.sh",
        "requirements-dev.txt",
    ):
        assert classify_diff_tier(path) == DiffRiskTier.TIER1_MANDATORY, path

    # Executable bit elevates otherwise prose-like file to Tier 1
    assert classify_diff_tier("tools/run.txt", new_mode="100755") == DiffRiskTier.TIER1_MANDATORY

    # Tier 2: ordinary tests
    for path in (
        "tests/unit/test_review.py",
        "web/src/App.test.tsx",
        "web/src/utils.spec.ts",
    ):
        assert classify_diff_tier(path) == DiffRiskTier.TIER2_TESTS, path

    # Tier 3: docs & prose
    for path in (
        "docs/architecture.md",
        "README.md",
        "AGENTS.md",
        "CHANGELOG.md",
    ):
        assert classify_diff_tier(path) == DiffRiskTier.TIER3_DOCS, path

    # Tier 4: verified lockfiles, minified bundles, binary summaries
    for path in (
        "package-lock.json",
        "web/package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "poetry.lock",
        "uv.lock",
        "Cargo.lock",
        "web/dist/app.min.js",
    ):
        assert classify_diff_tier(path) == DiffRiskTier.TIER4_NOISE, path
    assert classify_diff_tier("assets/logo.png", is_binary=True) == DiffRiskTier.TIER4_NOISE


def test_oversized_single_file_oversized_hunk_and_multibyte_utf8_chunking() -> None:
    # 1. Oversized single Tier-1 file (> 128 KiB) with multiple hunks
    big_multi_hunk = _make_multi_hunk_diff("forgecruise/giant.py", hunk_count=30, lines_per_hunk=60)
    assert len(big_multi_hunk.encode("utf-8")) > 140 * 1024

    plan = plan_priority_diff_shards(
        big_multi_hunk,
        max_shard_bytes=64 * 1024,
        max_inline_diff_bytes=128 * 1024,
        max_shards=8,
        shard_large_diffs=True,
    )
    assert plan.sharded is True
    assert len(plan.shards) >= 2
    for ps in plan.shards:
        assert ps.shard.byte_size <= 128 * 1024
        assert ps.shard.files == ["forgecruise/giant.py"]
        assert ps.shard.diff_text.startswith("diff --git a/forgecruise/giant.py")

    # Exact byte-union counts repeated file headers ONCE -> 100% coverage!
    covered: dict[str, list[tuple[int, int]]] = {"forgecruise/giant.py": []}
    for ps in plan.shards:
        for sp in ps.spans:
            covered[sp.file_path].append((sp.source_start, sp.source_end))
    rep = compute_diff_coverage_report(plan.eligible_files, covered)
    assert rep.diff_coverage_ratio == 1.0
    assert rep.tier1_coverage_ratio == 1.0
    assert rep.truncated_bytes == 0
    assert rep.tier1_truncated_bytes == 0

    # 2. Oversized single hunk (> 140 KiB) splits cleanly at line windows repeating file + hunk hdr
    big_single_hunk = _make_single_hunk_diff("forgecruise/single_hunk.py", line_count=1800)
    assert len(big_single_hunk.encode("utf-8")) > 140 * 1024
    hunk_slices = split_file_diff_into_bounded_chunks(
        "forgecruise/single_hunk.py",
        big_single_hunk,
        max_chunk_bytes=48 * 1024,
        tier=DiffRiskTier.TIER1_MANDATORY,
    )
    assert len(hunk_slices) >= 3
    all_intervals: list[tuple[int, int]] = []
    for sl in hunk_slices:
        assert sl.byte_size <= 48 * 1024
        assert "diff --git a/forgecruise/single_hunk.py" in sl.text
        assert "@@ -0,0 +1,1800 @@" in sl.text
        for rel in sl.spans:
            all_intervals.append((rel.source_start, rel.source_end))
    assert merge_byte_intervals(all_intervals) == [(0, len(big_single_hunk.encode("utf-8")))]

    # 3. Single-line multi-byte UTF-8 extreme never splits UTF-8 codepoints and covers 100%
    giant_utf8_line = "+" + ("中文🚀" * 6000) + "\n"
    utf8_diff = (
        "diff --git a/forgecruise/utf8.py b/forgecruise/utf8.py\n"
        "--- /dev/null\n"
        "+++ b/forgecruise/utf8.py\n"
        "@@ -0,0 +1,1 @@\n"
        f"{giant_utf8_line}"
    )
    utf8_slices = split_file_diff_into_bounded_chunks(
        "forgecruise/utf8.py",
        utf8_diff,
        max_chunk_bytes=16 * 1024,
        tier=DiffRiskTier.TIER1_MANDATORY,
    )
    assert len(utf8_slices) >= 4
    utf8_intervals: list[tuple[int, int]] = []
    for sl in utf8_slices:
        raw = sl.text.encode("utf-8")
        assert len(raw) <= 16 * 1024
        assert raw.decode("utf-8") == sl.text
        for rel in sl.spans:
            utf8_intervals.append((rel.source_start, rel.source_end))
    assert merge_byte_intervals(utf8_intervals) == [(0, len(utf8_diff.encode("utf-8")))]


def test_mixed_tier_priority_all_noise_threshold_gt_inline_and_exact_byte_union() -> None:
    # 1. Mixed Tier 1..4: package-lock.json NEVER starves Tier 1 (`pyproject.toml`, `conftest.py`,
    # `schema.d.ts`, `forgecruise/core.py`) and Tier 2 beats Tier 3 when shards are scarce.
    lock_diff = _make_single_hunk_diff("web/package-lock.json", line_count=3000)
    core_diff = _make_single_hunk_diff("forgecruise/core.py", line_count=350)
    pyproj_diff = _make_single_hunk_diff("pyproject.toml", line_count=40)
    conftest_diff = _make_single_hunk_diff("tests/conftest.py", line_count=40)
    schema_diff = _make_single_hunk_diff("web/src/api/schema.d.ts", line_count=60)
    test_diff = _make_single_hunk_diff("tests/unit/test_core.py", line_count=350)
    docs_diff = _make_single_hunk_diff("docs/big_guide.md", line_count=400)
    mixed = (
        lock_diff + docs_diff + test_diff + core_diff + pyproj_diff + conftest_diff + schema_diff
    )

    plan = plan_priority_diff_shards(
        mixed,
        max_shard_bytes=32 * 1024,
        max_inline_diff_bytes=32 * 1024,
        max_shards=3,
        shard_large_diffs=True,
    )
    assert len(plan.tier4_entries) == 1
    assert plan.tier4_entries[0].path == "web/package-lock.json"
    assert "web/package-lock.json" in plan.tier4_header
    assert "web/package-lock.json" not in plan.eligible_files
    # Every planned shard respects max_inline_diff_bytes
    assert all(ps.shard.byte_size <= 32 * 1024 for ps in plan.shards)
    all_shard_files = {f for ps in plan.shards for f in ps.shard.files}
    # All Tier-1 control & production files are included ahead of Tier-3 docs
    assert {
        "forgecruise/core.py",
        "pyproject.toml",
        "tests/conftest.py",
        "web/src/api/schema.d.ts",
    }.issubset(all_shard_files)
    assert "tests/unit/test_core.py" in all_shard_files
    assert "web/package-lock.json" not in all_shard_files

    # 2. All-noise lockfile diff -> empty eligible bytes -> ratios are None (never fabricated 1.0)
    noise_plan = plan_priority_diff_shards(
        lock_diff,
        max_shard_bytes=96 * 1024,
        max_inline_diff_bytes=128 * 1024,
        max_shards=8,
        shard_large_diffs=True,
    )
    assert noise_plan.eligible_files == {}
    assert len(noise_plan.tier4_entries) == 1
    noise_rep = compute_diff_coverage_report(noise_plan.eligible_files, {})
    assert noise_rep.diff_coverage_ratio is None
    assert noise_rep.tier1_coverage_ratio is None
    assert noise_rep.truncated_bytes == 0
    assert noise_rep.tier1_truncated_bytes == 0

    # 3. Historical/default ReviewResult leaves coverage None (never fabricated 1.0)
    legacy = ReviewResult(summary="legacy")
    assert legacy.diff_coverage_ratio is None
    assert legacy.tier1_coverage_ratio is None
    assert legacy.truncated_bytes == 0
    assert legacy.tier1_truncated_bytes == 0
    assert legacy.truncated_files == []
    assert legacy.wall_duration_ms is None

    # 4. shard_diff_threshold_bytes > max_inline_diff_bytes NEVER bypasses sharding!
    big_t1 = _make_single_hunk_diff("forgecruise/big.py", line_count=600)  # ~52 KiB
    assert 32 * 1024 < len(big_t1.encode("utf-8")) < 96 * 1024
    hi_thresh_plan = plan_priority_diff_shards(
        big_t1,
        max_shard_bytes=96 * 1024,
        max_inline_diff_bytes=32 * 1024,
        max_shards=4,
        shard_large_diffs=True,
    )
    assert hi_thresh_plan.sharded is True
    assert len(hi_thresh_plan.shards) >= 2
    assert all(ps.shard.byte_size <= 32 * 1024 for ps in hi_thresh_plan.shards)

    # 5. Overlap reconciliation counts intersecting intervals ONCE
    assert merge_byte_intervals([(0, 100), (50, 150), (0, 20), (200, 250)]) == [
        (0, 150),
        (200, 250),
    ]
    assert uncovered_byte_intervals(300, [(0, 150), (200, 250)]) == [(150, 200), (250, 300)]


# ---------------------------------------------------------------------------
# 3. Orchestrator Recovery, Disabled Sharding, max_review_shards=1, Wall Time,
#    and End-to-End Fail-Closed Gate #3 + Event + PR/Timeline Warnings
# ---------------------------------------------------------------------------


def test_orchestrator_recovery_disabled_sharding_max_shards_1_and_wall_duration(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec = _spec(allowed_paths=["app/"])
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-005-orch", "main")
    try:
        # Single oversized Tier-1 file (~48 KiB, > 16 KiB max_inline_diff_bytes)
        big_content = "\n".join(f"ITEM_{i:04d} = '{'q' * 75}'" for i in range(520)) + "\n"
        (wt / "app" / "oversized.py").write_text(big_content, encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "feat: oversized single Tier-1 file")
        diff_text = sandbox.get_diff(wt, base_sha)
        assert len(diff_text.encode("utf-8")) > 40 * 1024

        # Case A: max_review_shards=1 + recovery budget=4 -> bounded recovery closes Tier-1 gap
        class _ParallelTimedRunner:
            def __init__(self) -> None:
                self.calls: list[ReviewRequest] = []
                self._lock = threading.Lock()

            def run_coding(self, request: Any, lessons: Any) -> Any:
                raise NotImplementedError

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                with self._lock:
                    self.calls.append(request)
                time.sleep(0.04)
                return ReviewResult(summary="Clean shard.", findings=[], duration_ms=500)

        runner_rec = _ParallelTimedRunner()
        orch_rec = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner_rec,
            policy=ReviewPolicyConfig(
                shard_large_diffs=True,
                max_inline_diff_bytes=16 * 1024,
                shard_diff_threshold_bytes=16 * 1024,
                max_review_shards=1,
                max_parallel_shards=3,
                max_coverage_recovery_shards=6,
                fail_closed_on_tier1_truncation=True,
                skeptic_verifier_mode="off",
            ),
        )
        res_rec = orch_rec.execute_review(
            run_id="run-rec-1",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/oversized.py"],
        )
        assert res_rec.completion_status == ReviewCompletionStatus.COMPLETE
        assert res_rec.passed is True
        assert res_rec.tier1_coverage_ratio == 1.0
        assert res_rec.diff_coverage_ratio == 1.0
        assert res_rec.tier1_truncated_bytes == 0
        assert res_rec.truncated_files == []
        assert len(runner_rec.calls) >= 3
        assert all(c.max_inline_diff_bytes == 16 * 1024 for c in runner_rec.calls)
        # Summed provider duration_ms (500 * N) is strictly distinct from wall_duration_ms!
        assert res_rec.duration_ms == 500 * len(runner_rec.calls)
        assert res_rec.wall_duration_ms is not None
        assert res_rec.wall_duration_ms < res_rec.duration_ms

        # Case B: max_review_shards=1 + recovery budget=1 (insufficient) -> INCOMPLETE fail-closed
        runner_short = MockRunner()
        orch_short = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner_short,
            policy=ReviewPolicyConfig(
                shard_large_diffs=True,
                max_inline_diff_bytes=16 * 1024,
                shard_diff_threshold_bytes=16 * 1024,
                max_review_shards=1,
                max_coverage_recovery_shards=1,
                fail_closed_on_tier1_truncation=True,
                skeptic_verifier_mode="off",
            ),
        )
        res_short = orch_short.execute_review(
            run_id="run-short-1",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/oversized.py"],
        )
        assert res_short.findings == []
        assert res_short.completion_status == ReviewCompletionStatus.INCOMPLETE
        assert res_short.passed is False
        assert res_short.tier1_truncated_bytes > 0
        assert res_short.tier1_coverage_ratio is not None and res_short.tier1_coverage_ratio < 1.0
        assert res_short.truncated_files == ["app/oversized.py"]
        assert len(runner_short.review_calls) == 2  # 1 initial + 1 recovery
        assert "WARNING: Review diff coverage truncated" in res_short.summary
        assert res_short.incomplete_reason and "Fail-closed Tier-1" in res_short.incomplete_reason

        # Case C: disabled sharding (`shard_large_diffs=False`) -> single FULL call fails closed
        runner_noshard = MockRunner()
        orch_noshard = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner_noshard,
            policy=ReviewPolicyConfig(
                shard_large_diffs=False,
                max_inline_diff_bytes=16 * 1024,
                fail_closed_on_tier1_truncation=True,
                skeptic_verifier_mode="off",
            ),
        )
        res_noshard = orch_noshard.execute_review(
            run_id="run-noshard",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/oversized.py"],
        )
        assert len(runner_noshard.review_calls) == 1
        assert runner_noshard.review_calls[0].review_mode == ReviewMode.FULL
        assert res_noshard.completion_status == ReviewCompletionStatus.INCOMPLETE
        assert res_noshard.passed is False
        assert res_noshard.tier1_truncated_bytes > 0
        assert res_noshard.truncated_files == ["app/oversized.py"]

        # Case D: unexplained inventory mismatch (corrupted diff_text missing committed file)
        res_mismatch = orch_rec.execute_review(
            run_id="run-mismatch",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=(
                "diff --git a/app/other.py b/app/other.py\n"
                "--- /dev/null\n"
                "+++ b/app/other.py\n"
                "@@ -0,0 +1 @@\n"
                "+x=1\n"
            ),
            changed_files=["app/other.py"],
        )
        assert res_mismatch.completion_status == ReviewCompletionStatus.INCOMPLETE
        assert res_mismatch.passed is False
        assert (
            res_mismatch.incomplete_reason
            and "inventory mismatch" in res_mismatch.incomplete_reason
        )
    finally:
        sandbox.cleanup_worktree(wt)

    # Case E: All-noise lockfile diff via real Git manifest -> ratios are None and passes cleanly
    wt_noise, base_noise = sandbox.prepare_worktree("FIX-050", "fc/FIX-050-noise", "main")
    try:
        lock_body = "\n".join(f'  "pkg-{i}": "1.0.{i}",' for i in range(5000)) + "\n"
        (wt_noise / "package-lock.json").write_text("{\n" + lock_body + "}\n", encoding="utf-8")
        head_noise = sandbox.commit_all(wt_noise, "chore: update lockfile")
        noise_diff = sandbox.get_diff(wt_noise, base_noise)
        assert len(noise_diff.encode("utf-8")) > 100 * 1024

        runner_noise = MockRunner()
        orch_noise = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner_noise,
            policy=ReviewPolicyConfig(
                shard_large_diffs=True,
                max_inline_diff_bytes=16 * 1024,
                fail_closed_on_tier1_truncation=True,
                skeptic_verifier_mode="off",
            ),
        )
        res_noise = orch_noise.execute_review(
            run_id="run-noise-only",
            spec=_spec(spec_id="FIX-050"),
            worktree_path=wt_noise,
            base_sha=base_noise,
            head_sha=head_noise,
            round_num=0,
            diff_text=noise_diff,
            changed_files=["package-lock.json"],
        )
        assert res_noise.completion_status == ReviewCompletionStatus.COMPLETE
        assert res_noise.passed is True
        assert res_noise.diff_coverage_ratio is None
        assert res_noise.tier1_coverage_ratio is None
        assert res_noise.truncated_bytes == 0
        assert res_noise.tier1_truncated_bytes == 0
        assert len(runner_noise.review_calls) == 1
        assert "Summarized Tier-4 Noise Manifest" in runner_noise.review_calls[0].diff_text
        assert len(runner_noise.review_calls[0].diff_text.encode("utf-8")) <= 4096
    finally:
        sandbox.cleanup_worktree(wt_noise)


def test_workflow_tier1_truncation_trips_gate3_emits_sanitized_event_and_pr_timeline_warning(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo).model_copy(
        update={
            "review_policy": ReviewPolicyConfig(
                shard_large_diffs=False,
                max_inline_diff_bytes=16 * 1024,
                fail_closed_on_tier1_truncation=True,
                skeptic_verifier_mode="off",
            )
        }
    )
    spec = _spec(spec_id="FIX-055", allowed_paths=["app/"])
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec_store.save_spec(spec)

    big_payload = "\n".join(f"VAL_{i:04d} = '{'k' * 75}'" for i in range(450)) + "\n"
    # Include a secret-like path token in filename to verify event redaction
    secret_name = "app/ghp_SecretToken1234567890abcdef_big.py"
    runner = MockRunner(
        {
            spec.id: MockScenario(
                initial_files={secret_name: big_payload},
                findings_by_round={0: []},  # Reviewer reports 0 findings!
            )
        }
    )

    class _RecordingHost(LocalGitAdapter):
        def __init__(self, *args: Any, fail_comments: bool = False, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.comments: list[tuple[int, str]] = []
            self.fail_comments = fail_comments

        def post_comment(self, *, pr_number: int, body: str) -> None:
            if self.fail_comments:
                raise RuntimeError("simulated PR comment API failure")
            self.comments.append((pr_number, body))
            super().post_comment(pr_number=pr_number, body=body)

    with RuntimeStore(temp_repo / ".forgecruise" / "state" / "runtime.db") as store:
        sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
        host = _RecordingHost(temp_repo, store)
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=runner,
            host=host,
        )
        run = engine.execute_spec(spec)

        # Even with 0 findings, residual Tier-1 truncation fails closed at Gate #3!
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "Fail-closed Tier-1 coverage gate" in run.status_reason

        # Sanitized `review.coverage_truncated` event emitted with required structured payload
        events = store.list_events()
        cov_events = [ev for ev in events if ev.event_type == "review.coverage_truncated"]
        assert len(cov_events) == 1
        ev = cov_events[0]
        assert "ghp_SecretToken1234567890abcdef" not in ev.message
        assert ev.payload["run_id"] == run.id
        assert ev.payload["stage"] == "converge"
        assert ev.payload["round"] == 0
        assert ev.payload["mode"] == "full"
        assert ev.payload["base_sha"] == run.base_sha
        assert ev.payload["head_sha"] == run.head_sha
        assert 0.0 < ev.payload["tier1_coverage_ratio"] < 1.0
        assert ev.payload["tier1_truncated_bytes"] > 0
        assert ev.payload["truncated_files_count"] == 1
        assert ev.payload["fail_closed"] is True
        assert all(
            "ghp_SecretToken1234567890abcdef" not in fp for fp in ev.payload["truncated_files"]
        )

        # Timeline step and PR comment include the warning ONCE (no duplicate warning!)
        steps = store.list_steps(run.id)
        review_steps = [st for st in steps if st.kind.value == "review"]
        assert len(review_steps) == 1
        assert "WARNING: Review diff coverage truncated" in review_steps[0].summary
        assert len(host.comments) == 1
        assert host.comments[0][1].count("WARNING: Review diff coverage truncated") == 1

    # Also verify diagnostics are preserved cleanly when PR comment posting fails!
    spec2 = _spec(spec_id="FIX-056", allowed_paths=["app/"])
    spec_store.save_spec(spec2)
    runner.register_scenario(
        spec2.id,
        MockScenario(initial_files={"app/big2.py": big_payload}, findings_by_round={0: []}),
    )
    with RuntimeStore(temp_repo / ".forgecruise" / "state" / "runtime2.db") as store2:
        sandbox2 = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
        failing_host = _RecordingHost(temp_repo, store2, fail_comments=True)
        engine2 = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store2,
            sandbox=sandbox2,
            runner=runner,
            host=failing_host,
        )
        run2 = engine2.execute_spec(spec2)
        assert run2.phase == RunPhase.NEEDS_HUMAN
        assert run2.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "Fail-closed Tier-1 coverage gate" in run2.status_reason
        cov_events2 = [
            ev for ev in store2.list_events() if ev.event_type == "review.coverage_truncated"
        ]
        assert len(cov_events2) == 1
        review_steps2 = [st for st in store2.list_steps(run2.id) if st.kind.value == "review"]
        assert "WARNING: Review diff coverage truncated" in review_steps2[0].summary


# ---------------------------------------------------------------------------
# 4. Auto-Fix Round 1 Regressions: Unsharded Tier-4 Header Cap, Cross-Tier
#    Compaction, Non-LF Smuggling / Duplicate Chunks, and Repo-Local Git Config
# ---------------------------------------------------------------------------


def test_unsharded_path_omits_tier4_header_when_it_would_truncate_tier1(temp_repo: Path) -> None:
    hard_cap = 128 * 1024
    # Tier-1 file fits strictly inside 128 KiB (~130,000 B <= 131,072 B).
    tier1_diff = _make_single_hunk_diff("forgecruise/near_cap.py", line_count=1530)
    tier1_bytes = len(tier1_diff.encode("utf-8"))
    assert hard_cap - 1500 < tier1_bytes <= hard_cap

    # Many Tier-4 lockfiles/minified files generate a ~1.6 KiB header (> remaining slack).
    tier4_diffs = "".join(
        _make_single_hunk_diff(f"packages/pkg_{i:02d}/package-lock.json", line_count=5)
        for i in range(25)
    )
    combined_diff = tier4_diffs + tier1_diff

    # Unsharded path (e.g., shard_large_diffs=False or DELTA_VERIFY) must NOT prepend tier4_header
    # past hard_cap and truncate Tier-1 code!
    plan = plan_priority_diff_shards(
        combined_diff,
        max_shard_bytes=96 * 1024,
        max_inline_diff_bytes=hard_cap,
        max_shards=8,
        shard_large_diffs=False,
    )
    assert len(plan.tier4_header.encode("utf-8")) > (hard_cap - tier1_bytes)
    assert len(plan.shards) == 1
    assert plan.shards[0].shard.byte_size == tier1_bytes
    assert plan.shards[0].shard.byte_size <= hard_cap
    assert "Summarized Tier-4 Noise Manifest" not in plan.shards[0].shard.diff_text

    # When Tier-1 + header DOES fit within hard_cap, header is still prepended cleanly.
    small_t1 = _make_single_hunk_diff("forgecruise/small.py", line_count=20)
    small_plan = plan_priority_diff_shards(
        tier4_diffs + small_t1,
        max_shard_bytes=96 * 1024,
        max_inline_diff_bytes=hard_cap,
        max_shards=8,
        shard_large_diffs=False,
    )
    assert len(small_plan.shards) == 1
    assert small_plan.shards[0].shard.byte_size <= hard_cap
    assert "Summarized Tier-4 Noise Manifest" in small_plan.shards[0].shard.diff_text

    # End-to-end orchestrator check with shard_large_diffs=False: must pass with 100% Tier-1.
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, base_sha = sandbox.prepare_worktree("FIX-057", "fc/FIX-057-unsharded-hdr", "main")
    try:
        # ~15.8 KiB Tier-1 file vs 16 KiB hard_cap + 12 Tier-4 lockfiles -> header > remaining room
        body = "\n".join(f"ROW_{i:04d} = '{'a' * 68}'" for i in range(186)) + "\n"
        (wt / "app" / "near_cap.py").write_text(body, encoding="utf-8")
        for i in range(12):
            p = wt / "locks" / f"service_{i:02d}" / "package-lock.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "feat: near-cap tier1 plus tier4 lockfiles")
        diff_text = sandbox.get_diff(wt, base_sha)

        runner = MockRunner()
        orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner,
            policy=ReviewPolicyConfig(
                shard_large_diffs=False,
                max_inline_diff_bytes=16 * 1024,
                fail_closed_on_tier1_truncation=True,
                skeptic_verifier_mode="off",
            ),
        )
        res = orch.execute_review(
            run_id="run-unsharded-tier4-hdr",
            spec=_spec(spec_id="FIX-057"),
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/near_cap.py"],
        )
        assert res.completion_status == ReviewCompletionStatus.COMPLETE
        assert res.passed is True
        assert res.tier1_coverage_ratio == 1.0
        assert res.tier1_truncated_bytes == 0
    finally:
        sandbox.cleanup_worktree(wt)


def test_cross_tier_compaction_prevents_tier2_starvation_under_default_budget() -> None:
    policy = ReviewPolicyConfig()
    assert policy.shard_diff_threshold_bytes == 96 * 1024
    assert policy.max_inline_diff_bytes == 128 * 1024
    assert policy.max_review_shards == 8

    # 8 Tier-1 modules of ~60 KiB each (480 KiB) + 1 Tier-2 test file of ~70 KiB (550 KiB total).
    t1_paths = [f"pkg_{i}/module_{i}.py" for i in range(8)]
    t1_diffs = "".join(_make_single_hunk_diff(path, line_count=720) for path in t1_paths)
    t2_path = "tests/unit/test_modules.py"
    t2_diff = _make_single_hunk_diff(t2_path, line_count=840)

    plan = plan_priority_diff_shards(
        t1_diffs + t2_diff,
        max_shard_bytes=policy.shard_diff_threshold_bytes,
        max_inline_diff_bytes=policy.max_inline_diff_bytes,
        max_shards=policy.max_review_shards,
        shard_large_diffs=True,
    )
    assert len(plan.shards) <= policy.max_review_shards
    assert all(ps.shard.byte_size <= policy.max_inline_diff_bytes for ps in plan.shards)
    included_files = {fp for ps in plan.shards for fp in ps.shard.files}
    assert set(t1_paths).issubset(included_files)
    assert t2_path in included_files

    covered: dict[str, list[tuple[int, int]]] = {}
    for ps in plan.shards:
        for sp in ps.spans:
            covered.setdefault(sp.file_path, []).append((sp.source_start, sp.source_end))
    rep = compute_diff_coverage_report(plan.eligible_files, covered)
    assert rep.tier1_coverage_ratio == 1.0
    assert rep.diff_coverage_ratio == 1.0
    assert rep.truncated_bytes == 0

    # Verify compaction still NEVER merges buckets past max_inline_diff_bytes when impossible.
    oversized_t1 = "".join(
        _make_single_hunk_diff(f"heavy_{i}/mod.py", line_count=840) for i in range(10)
    )
    heavy_plan = plan_priority_diff_shards(
        oversized_t1,
        max_shard_bytes=policy.shard_diff_threshold_bytes,
        max_inline_diff_bytes=policy.max_inline_diff_bytes,
        max_shards=policy.max_review_shards,
        shard_large_diffs=True,
    )
    assert len(heavy_plan.shards) == policy.max_review_shards
    assert all(ps.shard.byte_size <= policy.max_inline_diff_bytes for ps in heavy_plan.shards)


def test_manifest_and_sharding_block_non_lf_smuggling_and_unexpected_duplicate_chunks(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, _base = sandbox.prepare_worktree("FIX-058", "fc/FIX-058-smuggling", "main")
    try:
        (wt / "app" / "auth.py").write_text(
            "def check_auth():\n    return True\n", encoding="utf-8"
        )
        (wt / "package-lock.json").write_text('{"version": "1.0.0"}\n', encoding="utf-8")
        (wt / "app" / "link_target.txt").write_text("regular\n", encoding="utf-8")
        sha1 = sandbox.commit_all(wt, "chore: baseline auth and lockfile")

        # Inject form-feed (\x0c), Unicode LS (\u2028), and bare CR (\r) smuggling payloads
        # inside Tier-1 auth.py alongside a real package-lock.json edit and a real typechange.
        smuggled_code = (
            "def check_auth():\n"
            "    # \x0cdiff --git a/package-lock.json b/package-lock.json\n"
            "    # \u2028diff --git a/package-lock.json b/package-lock.json\n"
            "    # \rdiff --git a/package-lock.json b/package-lock.json\n"
            "    # CRITICAL_AFTER_SMUGGLE_SENTINEL\n"
            "    return False\n"
        )
        (wt / "app" / "auth.py").write_bytes(smuggled_code.encode("utf-8"))
        (wt / "package-lock.json").write_text('{"version": "1.0.1"}\n', encoding="utf-8")
        (wt / "app" / "link_target.txt").unlink()
        (wt / "app" / "link_target.txt").symlink_to("auth.py")
        sha2 = sandbox.commit_all(wt, "feat: auth edit with control chars, lockfile, and symlink T")

        manifest = sandbox.get_diff_manifest(wt, sha1, sha2)
        by_path = {entry.path: entry for entry in manifest}
        assert by_path["app/auth.py"].change_kind == "M"
        assert by_path["package-lock.json"].change_kind == "M"
        assert by_path["app/link_target.txt"].change_kind == "T"

        diff_text, _ = sandbox.get_diff_between(wt, sha1, sha2)
        plan = plan_priority_diff_shards(
            diff_text,
            manifest=manifest,
            max_shard_bytes=64 * 1024,
            max_inline_diff_bytes=128 * 1024,
            max_shards=8,
            shard_large_diffs=True,
        )
        assert plan.inventory_mismatch_reason is None
        assert "app/auth.py" in plan.eligible_files
        auth_tier, auth_chunk, auth_bytes = plan.eligible_files["app/auth.py"]
        assert auth_tier == DiffRiskTier.TIER1_MANDATORY
        assert "CRITICAL_AFTER_SMUGGLE_SENTINEL" in auth_chunk
        assert auth_bytes == by_path["app/auth.py"].byte_size
        assert any("CRITICAL_AFTER_SMUGGLE_SENTINEL" in ps.shard.diff_text for ps in plan.shards)

        # Forged duplicate `diff --git` chunk for a non-typechange (`M`) path MUST fail closed!
        forged_dup_diff = (
            "diff --git a/app/auth.py b/app/auth.py\n"
            "--- a/app/auth.py\n"
            "+++ b/app/auth.py\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "+b\n"
            "diff --git a/package-lock.json b/package-lock.json\n"
            "--- a/package-lock.json\n"
            "+++ b/package-lock.json\n"
            "@@ -1 +1 @@\n"
            "-1\n"
            "+2\n"
            "diff --git a/package-lock.json b/package-lock.json\n"
            "--- a/package-lock.json\n"
            "+++ b/package-lock.json\n"
            "@@ -2 +2 @@\n"
            "-3\n"
            "+4\n"
        )
        with pytest.raises(WorkspaceError, match="Unexpected duplicate diff chunk"):
            GitWorktreeSandbox._measure_no_renames_chunk_bytes(
                forged_dup_diff,
                expected_change_kinds={"app/auth.py": "M", "package-lock.json": "M"},
            )

        forged_manifest = [
            DiffManifestEntry(path="app/auth.py", change_kind="M", byte_size=100),
            DiffManifestEntry(path="package-lock.json", change_kind="M", byte_size=100),
        ]
        forged_plan = plan_priority_diff_shards(
            forged_dup_diff,
            manifest=forged_manifest,
            max_shard_bytes=64 * 1024,
            max_inline_diff_bytes=128 * 1024,
            max_shards=8,
        )
        assert forged_plan.inventory_mismatch_reason is not None
        assert "duplicate_chunks" in forged_plan.inventory_mismatch_reason
    finally:
        sandbox.cleanup_worktree(wt)


def test_diff_and_manifest_immune_to_repo_local_diff_and_color_config(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, base_sha = sandbox.prepare_worktree("FIX-059", "fc/FIX-059-gitconfig", "main")
    try:
        # Configure hostile repo-local `.git/config` formatting options.
        for key, val in (
            ("diff.noprefix", "true"),
            ("diff.mnemonicPrefix", "true"),
            ("color.diff", "always"),
            ("color.ui", "always"),
            ("diff.submodule", "diff"),
            ("diff.relative", "true"),
        ):
            sandbox._run_git(["config", "--local", key, val], cwd=wt)

        (wt / "app" / "styled.py").write_text("VALUE = 1\n", encoding="utf-8")
        sha1 = sandbox.commit_all(wt, "feat: add styled.py")

        # Pinned SHA-to-SHA manifest + get_diff_between
        pinned_manifest = sandbox.get_diff_manifest(wt, base_sha, sha1)
        assert [e.path for e in pinned_manifest] == ["app/styled.py"]
        assert pinned_manifest[0].change_kind == "A"
        assert pinned_manifest[0].byte_size > 0

        between_diff, between_files = sandbox.get_diff_between(wt, base_sha, sha1)
        assert between_files == ["app/styled.py"]
        assert "\x1b[" not in between_diff
        assert between_diff.startswith("diff --git a/app/styled.py b/app/styled.py\n")

        # Working-tree mode (`to_sha=None`, used by Round-0 where mnemonicPrefix emits c/ w/)
        (wt / "app" / "styled.py").write_text("VALUE = 2\n", encoding="utf-8")
        wt_manifest = sandbox.get_diff_manifest(wt, sha1, None)
        assert [e.path for e in wt_manifest] == ["app/styled.py"]
        assert wt_manifest[0].change_kind == "M"
        assert wt_manifest[0].byte_size > 0

        wt_diff = sandbox.get_diff(wt, sha1)
        assert "\x1b[" not in wt_diff
        assert wt_diff.startswith("diff --git a/app/styled.py b/app/styled.py\n")
        assert len(wt_diff.encode("utf-8")) == wt_manifest[0].byte_size
    finally:
        sandbox.cleanup_worktree(wt)
