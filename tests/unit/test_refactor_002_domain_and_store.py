"""Unit and regression tests for REFACTOR-002 declarative config, locked SpecStore,
transactional RuntimeStore, projections, and isolated LocalPrStore."""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Literal

import pytest
import yaml
from forgecruise import config as config_mod
from forgecruise import store as store_mod
from forgecruise.config import (
    ENV_CODING_EFFORT,
    ENV_CODING_MODEL,
    ENV_CONVERGE_EFFORT,
    ENV_CONVERGE_MODEL,
    ENV_REVIEW_EFFORT,
    ENV_REVIEW_MODEL,
    ENV_REVIEW_RUNNER,
    ConfigError,
    GitHubAppConfig,
    LocalOverridesConfig,
    OrcaConfig,
    ProjectConfig,
    ReviewPolicyConfig,
    RunnerKind,
    WorkspaceConfig,
    WorkspaceMode,
    detect_git_origin_url,
    is_engine_version_compatible,
    list_workspace_projects,
    load_config,
    load_workspace_project_context,
    local_overrides_path,
    normalize_git_url,
    project_config_path,
    project_dir_path,
    resolve_workspace,
    save_config,
    save_workspace_config,
)
from forgecruise.hosts.local import (
    LOCAL_HOST_DB_FILENAME,
    LocalGitAdapter,
    LocalGitError,
    LocalPrStore,
)
from forgecruise.models import (
    CheckStatus,
    CodingRequest,
    ControlIntentKind,
    ControlIntentStatus,
    FindingDelta,
    FindingDisposition,
    FindingSeverity,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    NeedsHumanGate,
    PullRequestState,
    ReasoningEffort,
    ReviewFinding,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecFrontmatter,
    SpecKind,
    SpecStatus,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    TimelineStep,
    compute_spec_sha,
)
from forgecruise.projections import build_spec_views, open_readonly_runtime_store
from forgecruise.specs import (
    FilesystemSpecStore,
    SpecValidationError,
    parse_spec_markdown,
    render_spec_markdown,
    slugify,
)
from forgecruise.store import (
    _V7_COLUMNS,
    LATEST_SCHEMA_VERSION,
    SSE_QUEUE_MAXSIZE,
    RuntimeStore,
)

# ---------------------------------------------------------------------------
# 1. Declarative Single-Model Layered Config
# ---------------------------------------------------------------------------


def test_declarative_layered_config_null_clearing_case_insensitive_and_non_mapping_errors(
    tmp_path: Path,
) -> None:
    ws_root = tmp_path / "ws"
    repo_dir = tmp_path / "svc-repo"
    repo_dir.mkdir()

    ws_cfg = WorkspaceConfig(
        runner=RunnerKind.ANTIGRAVITY,
        coding_model="gemini-pro",
        coding_effort=ReasoningEffort.HIGH,
        review_model="gpt-5",
        review_effort=ReasoningEffort.MEDIUM,
        converge_model="claude-opus",
        converge_effort=ReasoningEffort.MAX,
        owner_filter="team-lead",
        orca=OrcaConfig(coding_agent="codex", repo_selector="orca-ws-repo", setup_policy="run"),
        review_policy=ReviewPolicyConfig(
            require_evidence_trace=True,
            skeptic_verifier_model="gemini-flash",
            skeptic_verifier_effort=ReasoningEffort.LOW,
        ),
    )
    save_workspace_config(ws_root, ws_cfg)

    proj_dir = project_dir_path(ws_root, ws_cfg, "svc")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "svc",
                "repo_path": str(repo_dir),
                # Explicit null clears nested orca.repo_selector while keeping orca.coding_agent
                "orca": {"repo_selector": None, "turn_timeout_sec": 300},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    ctx_base = load_workspace_project_context(ws_root, "svc", apply_overrides=False)
    assert ctx_base.config.coding_model == "gemini-pro"
    assert ctx_base.config.coding_effort == ReasoningEffort.HIGH
    assert ctx_base.config.review_model == "gpt-5"
    assert ctx_base.config.converge_model == "claude-opus"
    assert ctx_base.config.review_policy.skeptic_verifier_model == "gemini-flash"
    assert ctx_base.config.review_policy.skeptic_verifier_effort == ReasoningEffort.LOW
    assert ctx_base.config.orca is not None
    assert ctx_base.config.orca.coding_agent == "codex"
    assert ctx_base.config.orca.repo_selector is None
    assert ctx_base.config.orca.turn_timeout_sec == 300
    assert ctx_base.config.orca.setup_policy == "run"

    # local.yaml: explicit `null` clears inherited scalar/nested blocks; case-insensitive key
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "coding_model": None,
                "review_policy": None,
                "projects": {
                    "SVC": {
                        "owner_filter": None,
                        "orca": None,
                        "review_model": "sonnet-4",
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    ctx_local = load_workspace_project_context(ws_root, "svc", env={})
    assert ctx_local.config.coding_model is None
    assert ctx_local.config.coding_effort == ReasoningEffort.HIGH  # absent key preserved
    assert ctx_local.config.owner_filter is None
    assert ctx_local.config.orca is None
    assert ctx_local.config.review_model == "sonnet-4"
    assert ctx_local.config.review_policy.skeptic_verifier_model is None  # reset to defaults

    # Env overrides beat local.yaml
    ctx_env = load_workspace_project_context(
        ws_root,
        "svc",
        env={
            ENV_CODING_MODEL: "env-code",
            ENV_CODING_EFFORT: "low",
            ENV_REVIEW_MODEL: "env-rev",
            ENV_REVIEW_EFFORT: "xhigh",
            ENV_CONVERGE_MODEL: "env-conv",
            ENV_CONVERGE_EFFORT: "none",
        },
    )
    assert ctx_env.config.coding_model == "env-code"
    assert ctx_env.config.coding_effort == ReasoningEffort.LOW
    assert ctx_env.config.review_model == "env-rev"
    assert ctx_env.config.review_effort == ReasoningEffort.XHIGH
    assert ctx_env.config.converge_model == "env-conv"
    assert ctx_env.config.converge_effort == ReasoningEffort.NONE

    with pytest.raises(ConfigError, match=ENV_CODING_EFFORT):
        load_workspace_project_context(ws_root, "svc", env={ENV_CODING_EFFORT: "ultra"})

    # Non-mapping nested YAML values raise clean ConfigError (never TypeError)
    for bad_payload in (
        {"orca": True},
        {"review_policy": 123},
        {"host_auth": ["not-a-dict"]},
        {"github_app": "not-a-dict"},
    ):
        local_overrides_path(ws_root).write_text(yaml.safe_dump(bad_payload), encoding="utf-8")
        with pytest.raises(ConfigError):
            load_workspace_project_context(ws_root, "svc", env={})


def test_config_rejects_legacy_model_keys_orca_review_fields_and_orca_review_runner(
    tmp_path: Path,
) -> None:
    save_config(tmp_path, ProjectConfig(project_name="clean"))

    from pydantic import ValidationError

    # Legacy *_antigravity_model keys rejected with ConfigError
    for old_key in (
        "antigravity_model",
        "review_antigravity_model",
        "converge_antigravity_model",
    ):
        local_overrides_path(tmp_path).write_text(
            yaml.safe_dump({old_key: "gemini-2.5-pro"}), encoding="utf-8"
        )
        with pytest.raises(ConfigError, match=old_key):
            load_config(tmp_path, env={})

    local_overrides_path(tmp_path).write_text(
        yaml.safe_dump({"review_policy": {"skeptic_verifier_antigravity_model": "gemini-low"}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="skeptic_verifier_antigravity_model"):
        load_config(tmp_path, env={})

    # Legacy env var rejected
    local_overrides_path(tmp_path).unlink()
    with pytest.raises(ConfigError, match=ENV_CODING_MODEL):
        load_config(tmp_path, env={"FORGECRUISE_ANTIGRAVITY_MODEL": "gemini-pro"})

    # Deprecated orca.review_* fields rejected via extra="forbid"
    for deprecated_orca_key in ("review_agent", "review_model", "review_effort"):
        with pytest.raises(ValidationError, match=deprecated_orca_key):
            OrcaConfig.model_validate({deprecated_orca_key: "codex"})
        local_overrides_path(tmp_path).write_text(
            yaml.safe_dump({"orca": {deprecated_orca_key: "codex"}}), encoding="utf-8"
        )
        with pytest.raises(ConfigError, match=deprecated_orca_key):
            load_config(tmp_path, env={})

    # review_runner: orca rejected in ProjectConfig, local.yaml, and env
    local_overrides_path(tmp_path).unlink()
    with pytest.raises(ConfigError, match="review_runner"):
        ProjectConfig(review_runner=RunnerKind.ORCA)
    local_overrides_path(tmp_path).write_text(
        yaml.safe_dump({"review_runner": "orca"}), encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="review_runner"):
        load_config(tmp_path, env={})
    local_overrides_path(tmp_path).unlink()
    with pytest.raises(ConfigError, match="review_runner"):
        load_config(tmp_path, env={ENV_REVIEW_RUNNER: "orca"})


def test_config_helpers_url_semver_projects_resolve_and_git_origin(tmp_path: Path) -> None:
    # 1. normalize_git_url: case-fold before .removesuffix('.git'), file://, default ports
    assert normalize_git_url("https://GitHub.com:443/Org/Repo.GIT") == "github.com/org/repo"
    assert normalize_git_url("ssh://git@GitHub.com:22/Org/Repo.GIT/") == "github.com/org/repo"
    assert normalize_git_url("git@GitHub.com:Org/Repo.GIT") == "github.com/org/repo"
    assert (
        normalize_git_url("https://git.internal:8443/Org/Repo.git") == "git.internal:8443/org/repo"
    )
    assert (
        normalize_git_url("ssh://git@git.internal:2222/Org/Repo.git")
        == "git.internal:2222/org/repo"
    )
    local_path = tmp_path / "BareRepo.git"
    local_path.mkdir()
    assert normalize_git_url(f"file://{local_path}") == normalize_git_url(str(local_path))

    # 2. is_engine_version_compatible: SemVer / PEP-440 pre-release ordering
    assert is_engine_version_compatible("1.0.0rc1", "1.0.0") is False
    assert is_engine_version_compatible("1.0.0", "1.0.0rc1") is True
    assert is_engine_version_compatible("1.0.0-alpha.1", "1.0.0-beta.1") is False
    assert is_engine_version_compatible("1.0.0-beta.1", "1.0.0-alpha.1") is True
    assert is_engine_version_compatible("1.0.0-rc.1", "1.0.0") is False
    assert is_engine_version_compatible("1.0.0rc10", "1.0.0rc2") is True
    assert is_engine_version_compatible("1.0.0+build.99", "1.0.0") is True

    # 3. list_workspace_projects skips invalid project ID directories
    ws = tmp_path / "workspace"
    ws_cfg = WorkspaceConfig()
    save_workspace_config(ws, ws_cfg)
    for dirname in ("good-api", "BadUpper", "has space", ".hidden"):
        p_dir = ws / "projects" / dirname
        p_dir.mkdir(parents=True)
        (p_dir / "config.yaml").write_text("project_name: x\nrepo_path: /tmp\n", encoding="utf-8")
    assert list_workspace_projects(ws) == ["good-api"]

    # 4. resolve_workspace: nearest config.yaml beats ancestor workspace.yaml, and preserves
    #    cfg.repo_path when apply_overrides=False
    nested_single = ws / "standalone"
    target_dir = tmp_path / "external-target"
    target_dir.mkdir()
    save_config(
        nested_single,
        ProjectConfig(project_name="nested", repo_path=str(target_dir)),
    )
    resolved = resolve_workspace(nested_single, explicit_path=True, apply_overrides=False, env={})
    assert resolved.mode == WorkspaceMode.SINGLE_REPO
    assert resolved.target_repo == target_dir.resolve()

    # 5. Hand-rolled .git/config parser removed; detect_git_origin_url uses `git config`
    assert not hasattr(config_mod, "_read_origin_from_git_config")
    git_repo = tmp_path / "git-origin-repo"
    git_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=git_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/example/demo.git"],
        cwd=git_repo,
        check=True,
        capture_output=True,
    )
    assert detect_git_origin_url(git_repo) == "https://github.com/example/demo.git"


# ---------------------------------------------------------------------------
# 2. Clean Domain Models
# ---------------------------------------------------------------------------


def test_domain_models_new_primitives_and_strict_frontmatter_validation(tmp_path: Path) -> None:
    assert RunPhase.HANDED_OFF.is_transient is False
    run_live = RunRecord(
        id="run-001",
        spec_id="FIX-001",
        phase=RunPhase.CODING,
        branch_name="fc/FIX-001-x",
        target_branch="main",
        had_human_intervention=True,
        lease_expires_at="2026-12-23T12:00:00Z",
        lease_owner_pid=4242,
    )
    assert run_live.is_live is True
    assert run_live.model_copy(update={"phase": RunPhase.HANDED_OFF}).is_live is False

    # ReviewResult.passed requires ACTIVE severity.blocks_merge
    refuted_blocker = ReviewFinding(
        id="f-1",
        run_id="run-001",
        round_num=0,
        severity=FindingSeverity.BLOCKER,
        title="False positive",
        disposition=FindingDisposition.REFUTED_BY_VERIFIER,
        delta=FindingDelta.NEW,
        previous_severity=FindingSeverity.MAJOR,
    )
    out_of_scope_major = ReviewFinding(
        id="f-2",
        run_id="run-001",
        round_num=0,
        severity=FindingSeverity.MAJOR,
        title="Pre-existing",
        disposition=FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
    )
    assert ReviewResult(summary="ok", findings=[refuted_blocker, out_of_scope_major]).passed is True
    active_major = out_of_scope_major.model_copy(update={"disposition": FindingDisposition.ACTIVE})
    assert ReviewResult(summary="fail", findings=[refuted_blocker, active_major]).passed is False

    # SpecFrontmatter strips title/target_branch, coalesces YAML null lists, validates refnames
    fm = SpecFrontmatter.model_validate(
        {
            "id": "FIX-001",
            "title": "  Clean title  ",
            "target_branch": "  feat/valid-branch  ",
            "depends_on": None,
            "allowed_paths": None,
            "authorized_protected_paths": None,
            "coding_model": "  gpt-5  ",
            "coding_effort": "HIGH",
            "review_model": "  claude-sonnet  ",
            "review_effort": "medium",
        }
    )
    assert fm.title == "Clean title"
    assert fm.target_branch == "feat/valid-branch"
    assert fm.depends_on == []
    assert fm.allowed_paths == []
    assert fm.authorized_protected_paths == []
    assert fm.coding_model == "gpt-5"
    assert fm.coding_effort == ReasoningEffort.HIGH
    assert fm.review_model == "claude-sonnet"
    assert fm.review_effort == ReasoningEffort.MEDIUM

    # Whitespace-only title rejected
    with pytest.raises(ValueError):
        SpecFrontmatter(id="FIX-001", title="   ")

    # Invalid Git refnames rejected
    for bad_branch in (
        "-leading-dash",
        "feat..bad",
        "has space",
        "ctrl\x07char",
        "bad/.hidden",
        "bad.lock",
        "a@{0}",
        "@",
        "bad~1",
    ):
        with pytest.raises(ValueError):
            SpecFrontmatter(id="FIX-001", title="Ok", target_branch=bad_branch)

    # Per-spec model/effort preserved across to_frontmatter(), render, parse, Coding/ReviewRequest
    contract = SpecContract(**fm.model_dump(), slug="clean-title", body_markdown="## Goal\nOk.\n")
    rendered = render_spec_markdown(contract)
    assert "coding_model: gpt-5" in rendered
    assert "coding_effort: high" in rendered
    assert "review_model: claude-sonnet" in rendered
    assert "review_effort: medium" in rendered
    reparsed = parse_spec_markdown(rendered, slug="clean-title")
    assert reparsed.coding_model == "gpt-5"
    assert reparsed.review_effort == ReasoningEffort.MEDIUM

    c_req = CodingRequest(
        run_id="run-1",
        spec=reparsed,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        model="gpt-5",
        effort=ReasoningEffort.HIGH,
    )
    r_req = ReviewRequest(
        run_id="run-1",
        spec=reparsed,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        head_sha="b" * 40,
        diff_text="+x\n",
        model="claude-sonnet",
        effort=ReasoningEffort.MEDIUM,
    )
    assert c_req.model == "gpt-5" and c_req.effort == ReasoningEffort.HIGH
    assert r_req.model == "claude-sonnet" and r_req.effort == ReasoningEffort.MEDIUM


# ---------------------------------------------------------------------------
# 3. Locked & Hardened FilesystemSpecStore
# ---------------------------------------------------------------------------


def test_spec_parser_bom_fence_whitespace_block_scalars_and_forbidden_keys() -> None:
    raw = (
        "\ufeff---   \r\n"
        "id: FIX-007\r\n"
        "title: Handle BOM and block scalars\r\n"
        "kind: fix\r\n"
        "verify_cmd: |\r\n"
        "  echo start\r\n"
        "  ---\r\n"
        "  echo end\r\n"
        "---  \r\n\r\n"
        "## Goal\nBody text.\n"
    )
    parsed = parse_spec_markdown(raw, slug="bom-test")
    assert parsed.id == "FIX-007"
    assert parsed.verify_cmd is not None and "---" in parsed.verify_cmd
    assert "Body text." in parsed.body_markdown

    # Reject forbidden derived keys in frontmatter
    for forbidden_key, val in (
        ("slug", "injected"),
        ("archived", "true"),
        ("body_markdown", "injected"),
        ("file_path", "specs/evil.md"),
    ):
        bad = f"---\nid: FIX-008\ntitle: Bad\n{forbidden_key}: {val}\n---\n\n## Goal\nX\n"
        with pytest.raises(SpecValidationError, match=forbidden_key):
            parse_spec_markdown(bad)


def test_spec_store_slugless_dirs_non_ascii_and_concurrent_mutations(tmp_path: Path) -> None:
    store = FilesystemSpecStore(tmp_path / "specs", repo_root=tmp_path)
    store.ensure_dirs()

    # Non-ASCII slugify works deterministically
    zh_slug = slugify("修复登录超时")
    assert zh_slug.startswith("spec-") and zh_slug == slugify("修复登录超时")
    assert slugify("Café API") == "cafe-api"

    # Slugless directory with non-ASCII title: save_spec & archive_spec leave ZERO duplicates
    slugless_dir = store.active_dir / "FIX-001"
    slugless_dir.mkdir(parents=True)
    (slugless_dir / "spec.md").write_text(
        "---\nid: FIX-001\ntitle: 修复登录超时\nkind: fix\nstatus: draft\n---\n\n## Goal\nFix.\n",
        encoding="utf-8",
    )
    trailing_dash_dir = store.active_dir / "FIX-002-"
    trailing_dash_dir.mkdir(parents=True)
    (trailing_dash_dir / "spec.md").write_text(
        "---\nid: FIX-002\ntitle: Trailing dash\nkind: fix\nstatus: draft\n---\n\n## Goal\nFix.\n",
        encoding="utf-8",
    )

    loaded = store.get_spec("FIX-001")
    ready = store.mark_ready(loaded.id)
    assert ready.status == SpecStatus.READY
    assert len(list(store.active_dir.iterdir())) == 2  # No duplicate directory created!

    archived = store.archive_spec("FIX-001")
    assert archived.archived is True
    assert not slugless_dir.exists()
    assert len([s for s in store.list_specs(include_archived=True) if s.id == "FIX-001"]) == 1

    store.mark_ready("FIX-002")
    assert len([s for s in store.list_specs(include_archived=True) if s.id == "FIX-002"]) == 1

    # Concurrent create_spec + mark_ready calls produce unique IDs with zero corruption
    def _worker(idx: int) -> str:
        created = store.create_spec(kind=SpecKind.FIX, slug=f"concurrent-{idx}")
        store.mark_ready(created.id)
        return created.id

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        created_ids = list(pool.map(_worker, range(12)))

    assert len(set(created_ids)) == 12
    all_specs = store.list_specs(include_archived=True)
    assert len({s.id for s in all_specs}) == len(all_specs)


def test_spec_graph_exact_id_transitive_lineage_base_cycles_closed_siblings_and_ambiguous_promos(
    tmp_path: Path,
) -> None:
    store = FilesystemSpecStore(tmp_path / "specs", repo_root=tmp_path)

    # Multi-hop transitive branch lineage: feat/sub -> feat/epic -> main
    s_main = store.create_spec(kind=SpecKind.FIX, slug="main-root", target_branch="main")
    s_epic = store.create_spec(
        kind=SpecKind.FIX,
        slug="epic-mid",
        target_branch="feat/epic",
        base_branch="main",
        depends_on=[s_main.id],
    )
    s_sub = store.create_spec(
        kind=SpecKind.FIX,
        slug="sub-leaf",
        target_branch="feat/sub",
        base_branch="feat/epic",
        depends_on=[s_main.id],  # 2-hop transitive ancestor!
    )
    assert store.validate_dependency_graph() == []

    # Archived MERGED spec must NOT be poisoned when a sibling declaring base_branch is closed
    store.archive_spec(s_sub.id)
    store.set_status(s_epic.id, SpecStatus.CLOSED)
    assert store.validate_dependency_graph() == []

    # Exact Spec ID matching: error on FIX-0010 must NOT bleed into check_spec("FIX-001")
    s_ten = store.create_spec(
        kind=SpecKind.FIX,
        spec_id="FIX-0010",
        slug="ten-bad-dep",
        depends_on=["FIX-999"],
    )
    assert store.check_spec(s_main.id) == []  # s_main.id is FIX-001
    assert any("FIX-999" in err for err in store.check_spec(s_ten.id))
    store.set_status(s_ten.id, SpecStatus.CLOSED)
    # Remove unknown dep by fixing FIX-0010 so graph is clean
    store.save_spec(store.get_spec("FIX-0010").model_copy(update={"depends_on": []}))

    # Detect base_branch cycles
    cyc_a = store.create_spec(
        kind=SpecKind.FIX, slug="cyc-a", target_branch="feat/cyc-a", base_branch="feat/cyc-b"
    )
    cyc_b = store.create_spec(
        kind=SpecKind.FIX, slug="cyc-b", target_branch="feat/cyc-b", base_branch="feat/cyc-a"
    )
    cycle_errors = store.validate_dependency_graph()
    assert any("Branch lineage cycle" in err for err in cycle_errors)
    assert any("Branch lineage cycle" in err for err in store.check_spec(cyc_a.id))
    store.set_status(cyc_a.id, SpecStatus.CLOSED)
    store.set_status(cyc_b.id, SpecStatus.CLOSED)

    # Reject ambiguous active promotions from same promote_from to multiple targets
    p1 = store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-main",
        target_branch="main",
        promote_from="feat/shared",
    )
    p2 = store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-rel",
        target_branch="release/v1",
        promote_from="feat/shared",
    )
    amb_errors = store.validate_dependency_graph()
    assert any("Ambiguous active Promotion Specs" in err for err in amb_errors)
    assert any(p1.id in err and p2.id in err for err in amb_errors)


# ---------------------------------------------------------------------------
# 4. Transactional RuntimeStore, Read-Only Mode, Leases, Intents, Bounded SSE
# ---------------------------------------------------------------------------


def test_runtime_store_read_only_mode_and_concurrent_user_version_migrations(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "concurrent.db"

    # 8 concurrent read-write opens on a brand-new DB run versioned migrations cleanly
    def _open_and_query(_i: int) -> int:
        with RuntimeStore(db_path) as st:
            return st.schema_version()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        versions = list(pool.map(_open_and_query, range(8)))
    assert versions == [LATEST_SCHEMA_VERSION] * 8

    # Verify RuntimeStore has NO local_prs / local_commit_statuses tables
    with RuntimeStore(db_path, read_only=True) as ro:
        tables = {
            str(r[0])
            for r in ro._conn.execute(  # noqa: SLF001
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "local_prs" not in tables
        assert "local_commit_statuses" not in tables
        assert "run_counters" in tables
        assert "control_intents" in tables

        # Read-only mode executes zero writes and blocks mutations
        executed_sql: list[str] = []
        ro._conn.set_trace_callback(executed_sql.append)  # noqa: SLF001
        assert ro.list_runs() == []
        assert ro.list_pending_intents() == []
        ro._conn.set_trace_callback(None)  # noqa: SLF001
        assert all(
            not any(
                kw in sql.upper() for kw in ("CREATE ", "ALTER ", "INSERT ", "UPDATE ", "BEGIN")
            )
            for sql in executed_sql
        )
        with pytest.raises(sqlite3.OperationalError):
            ro.append_event("x", "should fail")


def test_runtime_store_claim_leases_handed_off_merged_block_and_control_intents(
    tmp_path: Path,
) -> None:
    with RuntimeStore(tmp_path / "runtime.db") as store:
        # 1. Claim allocates run-001 in O(1) with lease metadata
        r1 = store.claim_and_create_run(
            spec_id="FIX-001",
            phase=RunPhase.CODING,
            branch_name="fc/FIX-001-a",
            target_branch="main",
            max_autofix_rounds=2,
            lease_ttl_sec=120,
        )
        assert r1 is not None
        assert r1.id == "run-001"
        assert r1.lease_owner_pid == os.getpid()
        assert r1.lease_expires_at is not None

        # Active unexpired lease blocks double-claim
        assert (
            store.claim_and_create_run(
                spec_id="FIX-001",
                phase=RunPhase.CODING,
                branch_name="fc/FIX-001-a",
                target_branch="main",
                max_autofix_rounds=2,
            )
            is None
        )

        # Renew lease extends expiry
        renewed = store.renew_run_lease(r1.id, ttl_sec=600)
        assert renewed is not None
        assert renewed.lease_expires_at is not None
        assert renewed.lease_expires_at > r1.lease_expires_at

        # Ordinary update_run() must NEVER clobber a newer renewed lease
        kept = store.update_run(r1.model_copy(update={"lease_expires_at": "2020-01-01T00:00:00Z"}))
        assert kept.lease_expires_at == renewed.lease_expires_at

        # Expired lease (forced explicitly) is atomically reclaimed (prior run marked ABORTED)
        store.update_run(
            r1.model_copy(update={"lease_expires_at": "2020-01-01T00:00:00Z"}),
            preserve_newer_lease=False,
        )
        r2 = store.claim_and_create_run(
            spec_id="FIX-001",
            phase=RunPhase.CODING,
            branch_name="fc/FIX-001-a",
            target_branch="main",
            max_autofix_rounds=2,
        )
        assert r2 is not None and r2.id == "run-002"
        old_r1 = store.get_run(r1.id)
        assert old_r1 is not None and old_r1.phase == RunPhase.ABORTED

        # RunPhase.HANDED_OFF allows claiming (e.g. converge)
        store.update_run(r2.model_copy(update={"phase": RunPhase.HANDED_OFF}))
        r3 = store.claim_and_create_run(
            spec_id="FIX-001",
            phase=RunPhase.VERIFYING,
            stage=RunStage.CONVERGE,
            branch_name="fc/FIX-001-a",
            target_branch="main",
            max_autofix_rounds=2,
        )
        assert r3 is not None and r3.id == "run-003"

        # NEEDS_HUMAN blocked by default, allowed when explicitly resumable
        store.update_run(
            r3.model_copy(
                update={
                    "phase": RunPhase.NEEDS_HUMAN,
                    "needs_human_gate": NeedsHumanGate.AWAITING_PR_APPROVAL,
                    "had_human_intervention": True,
                }
            )
        )
        assert (
            store.claim_and_create_run(
                spec_id="FIX-001",
                phase=RunPhase.MERGING,
                branch_name="fc/FIX-001-a",
                target_branch="main",
                max_autofix_rounds=2,
            )
            is None
        )
        r4 = store.claim_and_create_run(
            spec_id="FIX-001",
            phase=RunPhase.MERGING,
            branch_name="fc/FIX-001-a",
            target_branch="main",
            max_autofix_rounds=2,
            allow_resumable_needs_human=True,
            resumable_gates={NeedsHumanGate.AWAITING_PR_APPROVAL},
        )
        assert r4 is not None and r4.id == "run-004"

        # RunPhase.MERGED blocks re-claiming
        store.update_run(r4.model_copy(update={"phase": RunPhase.MERGED}))
        assert (
            store.claim_and_create_run(
                spec_id="FIX-001",
                phase=RunPhase.CODING,
                branch_name="fc/FIX-001-a",
                target_branch="main",
                max_autofix_rounds=2,
            )
            is None
        )
        assert store.renew_run_lease(r4.id, ttl_sec=60) is None

        # add_step under BEGIN IMMEDIATE
        step = store.add_step(
            TimelineStep(
                id="step-1",
                run_id=r4.id,
                round_num=0,
                kind=StepKind.MERGE,
                status=StepStatus.PASSED,
                summary="Merged cleanly",
            )
        )
        assert store.list_steps(r4.id)[0].id == step.id

        # control_intents persistence & completion
        i1 = store.enqueue_intent(
            kind=ControlIntentKind.APPROVE_PR,
            spec_id="fix-001",
            payload={"approver": "alice"},
        )
        i2 = store.enqueue_intent(kind=ControlIntentKind.ABORT, spec_id="FIX-002")
        pending = store.list_pending_intents()
        assert [(i.id, i.kind, i.spec_id) for i in pending] == [
            (i1.id, ControlIntentKind.APPROVE_PR, "FIX-001"),
            (i2.id, ControlIntentKind.ABORT, "FIX-002"),
        ]
        done1 = store.complete_intent(i1.id, status=ControlIntentStatus.APPLIED)
        assert done1 is not None and done1.status == ControlIntentStatus.APPLIED
        assert done1.processed_at is not None
        done2 = store.complete_intent(
            i2.id, status=ControlIntentStatus.FAILED, error="already merged"
        )
        assert done2 is not None and done2.error == "already merged"
        assert store.list_pending_intents() == []


def test_runtime_store_bounded_sse_queue_and_closed_loop_guard(tmp_path: Path) -> None:
    async def _exercise() -> None:
        with RuntimeStore(tmp_path / "sse.db") as store:
            async with store.subscribe() as queue:
                assert queue.maxsize == SSE_QUEUE_MAXSIZE
                for idx in range(SSE_QUEUE_MAXSIZE + 40):
                    store.append_event("tick", f"msg-{idx}")
                await asyncio.sleep(0)
                assert queue.qsize() == SSE_QUEUE_MAXSIZE
                first_kept = queue.get_nowait()
                assert first_kept.message == "msg-40"

            # Inject a closed event loop directly into subscribers; append_event must not crash
            closed_loop = asyncio.new_event_loop()
            closed_loop.close()
            dead_queue: asyncio.Queue[object] = asyncio.Queue(maxsize=4)
            store._subscribers.add((closed_loop, dead_queue))  # type: ignore[arg-type]  # noqa: SLF001
            evt = store.append_event("after.close", "safe broadcast")
            assert evt.message == "safe broadcast"

    asyncio.run(_exercise())


# ---------------------------------------------------------------------------
# 5. Projections & Isolated LocalPrStore
# ---------------------------------------------------------------------------


def test_projections_stale_handoff_aborted_merged_ties_and_shlex_quote(tmp_path: Path) -> None:
    with RuntimeStore(tmp_path / "proj.db") as store:
        spec_aborted = SpecContract(
            id="FIX-001",
            slug="aborted-spec",
            title="Aborted Spec",
            kind=SpecKind.FIX,
            status=SpecStatus.READY,
            target_branch="main",
            spec_review=False,
        )
        spec_merged = SpecContract(
            id="FIX-002",
            slug="remote-merged",
            title="Remote Merged Spec",
            kind=SpecKind.FIX,
            status=SpecStatus.READY,
            target_branch="main",
            spec_review=False,
        )
        spec_tie = SpecContract(
            id="FIX-003",
            slug="tie-handoff",
            title="Tie Handoff Spec",
            kind=SpecKind.FIX,
            status=SpecStatus.READY,
            target_branch="main",
            spec_review=False,
        )

        # FIX-001: local ABORTED at 10:05:00Z vs stale handoff at 10:00:00Z
        store.create_run(
            RunRecord(
                id="run-001",
                spec_id="FIX-001",
                phase=RunPhase.ABORTED,
                branch_name="fc/FIX-001-aborted",
                target_branch="main",
                updated_at="2026-12-23T10:05:00Z",
                finished_at="2026-12-23T10:05:00Z",
            )
        )
        # FIX-003: local DISPATCH run at exact same second 10:00:00Z as HANDOFF envelope
        store.create_run(
            RunRecord(
                id="run-002",
                spec_id="FIX-003",
                phase=RunPhase.HANDED_OFF,
                stage=RunStage.DISPATCH,
                branch_name="fc/FIX-003-tie",
                target_branch="main",
                updated_at="2026-12-23T10:00:00Z",
            )
        )

        envelopes = {
            "FIX-001": HandoffEnvelope(
                project_id="proj",
                spec_id="FIX-001",
                spec_sha=compute_spec_sha(spec_aborted),
                executor_host="laptop-a",
                stage=HandoffStage.HANDOFF,
                state=HandoffState.READY_FOR_CONVERGE,
                updated_at="2026-12-23T10:00:00Z",
            ),
            "FIX-002": HandoffEnvelope(
                project_id="proj",
                spec_id="FIX-002",
                spec_sha=compute_spec_sha(spec_merged),
                executor_host="shared-b",
                stage=HandoffStage.DONE,
                state=HandoffState.MERGED,
                updated_at="2026-12-23T10:06:00Z",
            ),
            "FIX-003": HandoffEnvelope(
                project_id="proj",
                spec_id="FIX-003",
                spec_sha=compute_spec_sha(spec_tie),
                executor_host="laptop-a",
                stage=HandoffStage.HANDOFF,
                state=HandoffState.READY_FOR_CONVERGE,
                updated_at="2026-12-23T10:00:00Z",
            ),
        }

        views = build_spec_views(
            store,
            [spec_aborted, spec_merged, spec_tie],
            cli_project_flag=" --project bad;rm -rf /",
            default_branch="main",
            handoff_envelopes=envelopes,
        )
        by_id = {v.id: v for v in views}

        # 1. Stale handoff does NOT hijack newer ABORTED run; CLI hint is shlex-quoted!
        v1 = by_id["FIX-001"]
        assert v1.status == SpecStatus.READY
        assert v1.is_live is False
        assert v1.needs_you is False
        assert v1.handoff is None
        assert v1.project_default_branch == "main"
        assert v1.suggested_cli == "forgecruise run once --spec FIX-001 --project 'bad;rm -rf /'"

        # 2. HandoffState.MERGED projects MERGED + landed_on_default_branch accurately
        v2 = by_id["FIX-002"]
        assert v2.status == SpecStatus.MERGED
        assert v2.landed_on_default_branch is True
        assert v2.is_live is False
        assert v2.needs_you is False

        # 3. 1-second timestamp tie with HANDED_OFF selects handoff envelope cleanly
        v3 = by_id["FIX-003"]
        assert v3.status == SpecStatus.ACTIVE
        assert v3.is_live is True
        assert v3.handoff_state == HandoffState.READY_FOR_CONVERGE


def test_local_pr_store_isolation_reopen_checks_reset_and_closed_merged_guards(
    temp_repo: Path,
) -> None:
    state_dir = temp_repo / ".forgecruise" / "state"
    with RuntimeStore(state_dir / "runtime.db") as runtime_store:
        adapter = LocalGitAdapter(temp_repo, runtime_store)
        try:
            assert adapter.pr_store.db_path == state_dir / LOCAL_HOST_DB_FILENAME
            assert adapter.pr_store.db_path.is_file()

            pr_store: LocalPrStore = adapter.pr_store
            pr = pr_store.upsert_local_pr(
                spec_id="FIX-001",
                branch_name="fc/FIX-001-demo",
                target_branch="main",
                title="FIX-001: Demo",
                body="Initial body",
                head_sha="a" * 40,
            )
            assert pr.state == PullRequestState.OPEN
            assert pr.checks_status == CheckStatus.PASSED

            # Mark checks failed, then close PR -> mutations on closed PR must be rejected
            pr_store.set_local_pr_checks(
                pr_number=pr.number,
                status=CheckStatus.FAILED,
                summary="Unit test failed",
            )
            pr_store.set_local_pr_closed(pr_number=pr.number)

            with pytest.raises(LocalGitError, match="closed"):
                pr_store.append_local_pr_comment(pr_number=pr.number, body="late comment")
            with pytest.raises(LocalGitError, match="closed"):
                pr_store.set_local_pr_approved(pr_number=pr.number)
            with pytest.raises(LocalGitError, match="closed"):
                pr_store.set_local_pr_merged(pr_number=pr.number, merge_sha="b" * 40)

            # Reopening for a new cycle MUST reset checks_status & checks_summary
            reopened = pr_store.upsert_local_pr(
                spec_id="FIX-001",
                branch_name="fc/FIX-001-demo",
                target_branch="main",
                title="FIX-001: Demo retry",
                body="Retry body",
                head_sha="c" * 40,
            )
            assert reopened.state == PullRequestState.OPEN
            assert reopened.checks_status == CheckStatus.PASSED
            assert reopened.checks_summary == "Local checks clean"
            assert reopened.approved is False

            # Merge PR -> mutations on merged PR must be rejected
            merged = pr_store.set_local_pr_merged(pr_number=reopened.number, merge_sha="d" * 40)
            assert merged.state == PullRequestState.MERGED
            with pytest.raises(LocalGitError, match="merged"):
                pr_store.append_local_pr_comment(pr_number=merged.number, body="after merge")
            with pytest.raises(LocalGitError, match="merged"):
                pr_store.set_local_pr_approved(pr_number=merged.number)
            with pytest.raises(LocalGitError, match="merged"):
                pr_store.set_local_pr_merged(pr_number=merged.number, merge_sha="e" * 40)
        finally:
            adapter.close()


# ---------------------------------------------------------------------------
# 6. Auto-Fix Round 1 Regression Tests
# ---------------------------------------------------------------------------


def test_local_overrides_partial_github_app_does_not_crash_and_resolves_against_base() -> None:
    partial = LocalOverridesConfig.model_validate(
        {"github_app": {"private_key_path": "/local/override.pem"}}
    )
    # Partial overlay missing app_id/installation_id must not crash with ValidationError
    assert partial.github_app is None

    base = GitHubAppConfig(
        app_id=101,
        installation_id=202,
        bot_name="ws-bot[bot]",
        bot_email="ws-bot@example.com",
        private_key_path="/ws/default.pem",
    )
    resolved = partial.resolve_github_app(base)
    assert resolved is not None
    assert resolved.app_id == 101
    assert resolved.installation_id == 202
    assert resolved.private_key_path == "/local/override.pem"
    assert resolved.bot_email == "ws-bot@example.com"

    # Explicit null clearing inside partial overlay or top-level github_app
    clear_email = LocalOverridesConfig.model_validate({"github_app": {"bot_email": None}})
    assert clear_email.github_app is None
    resolved_cleared = clear_email.resolve_github_app(base)
    assert resolved_cleared is not None
    assert resolved_cleared.bot_email is None

    clear_all = LocalOverridesConfig.model_validate({"github_app": None})
    assert clear_all.github_app is None
    assert clear_all.resolve_github_app(base) is None

    # Complete local override returns GitHubAppConfig directly
    full = LocalOverridesConfig.model_validate(
        {"github_app": {"app_id": 303, "installation_id": 404}}
    )
    assert full.github_app is not None
    assert full.github_app.app_id == 303
    assert full.github_app.installation_id == 404

    # Resolving an incomplete overlay with no base raises ConfigError cleanly
    with pytest.raises(ConfigError, match="github_app"):
        partial.resolve_github_app(None)


def test_projections_handed_off_run_keeps_handoff_when_updated_at_lags_envelope(
    tmp_path: Path,
) -> None:
    with RuntimeStore(tmp_path / "proj_handed_off.db") as store:
        spec = SpecContract(
            id="FIX-010",
            slug="handoff-clock-skew",
            title="Handoff Clock Skew",
            kind=SpecKind.FIX,
            status=SpecStatus.READY,
            target_branch="main",
            spec_review=False,
        )
        # Local run stamped 2 seconds AFTER envelope.updated_at (cross-second push / NTP skew)
        store.create_run(
            RunRecord(
                id="run-001",
                spec_id="FIX-010",
                phase=RunPhase.HANDED_OFF,
                stage=RunStage.DISPATCH,
                branch_name="fc/FIX-010-handoff-clock-skew",
                target_branch="main",
                started_at="2026-12-23T09:59:50Z",
                updated_at="2026-12-23T10:00:02Z",
            )
        )
        envelope = HandoffEnvelope(
            project_id="proj",
            spec_id="FIX-010",
            spec_sha=compute_spec_sha(spec),
            executor_host="laptop-a",
            stage=HandoffStage.HANDOFF,
            state=HandoffState.READY_FOR_CONVERGE,
            updated_at="2026-12-23T10:00:00Z",
        )

        views = build_spec_views(
            store,
            [spec],
            default_branch="main",
            handoff_envelopes={"FIX-010": envelope},
        )
        assert len(views) == 1
        view = views[0]
        assert view.status == SpecStatus.ACTIVE
        assert view.is_live is True
        assert view.handoff is not None
        assert view.handoff_state == HandoffState.READY_FOR_CONVERGE
        assert view.handoff_stage == HandoffStage.HANDOFF
        assert view.suggested_cli is None


def test_spec_store_scoped_id_prefix_does_not_collide_or_corrupt_unscoped_id(
    tmp_path: Path,
) -> None:
    store = FilesystemSpecStore(tmp_path / "specs", repo_root=tmp_path)

    # Create scoped FIX-001-002 first (lexicographically sorts BEFORE FIX-001-zeta)
    scoped = store.create_spec(
        kind=SpecKind.FIX,
        spec_id="FIX-001-002",
        slug="alpha",
        title="Scoped Fix",
        target_branch="main",
    )
    # Creating unscoped FIX-001 must NOT overwrite FIX-001-002-alpha/spec.md
    unscoped = store.create_spec(
        kind=SpecKind.FIX,
        spec_id="FIX-001",
        slug="zeta",
        title="Unscoped Fix",
        target_branch="main",
    )
    assert scoped.file_path != unscoped.file_path
    assert {s.id for s in store.list_specs()} == {"FIX-001", "FIX-001-002"}

    # Mutating FIX-001 must leave FIX-001-002 completely untouched
    store.mark_ready("FIX-001")
    store.retarget_specs(["FIX-001"], target_branch="release/v1")
    assert store.get_spec("FIX-001").target_branch == "release/v1"
    assert store.get_spec("FIX-001").status == SpecStatus.READY
    assert store.get_spec("FIX-001-002").target_branch == "main"
    assert store.get_spec("FIX-001-002").status == SpecStatus.DRAFT

    # Archiving FIX-001-002 first, then archiving FIX-001 must NOT delete FIX-001-002 archive
    arch_scoped = store.archive_spec("FIX-001-002")
    arch_unscoped = store.archive_spec("FIX-001")
    assert arch_scoped.archived is True
    assert arch_unscoped.archived is True
    assert (tmp_path / arch_scoped.file_path).is_file()
    assert (tmp_path / arch_unscoped.file_path).is_file()
    assert {s.id for s in store.list_specs(include_archived=True)} == {"FIX-001", "FIX-001-002"}

    # Directory-name collision guard: FIX-2612 with slug "001-foo" vs existing FIX-2612-001-foo
    store.create_spec(
        kind=SpecKind.FIX,
        spec_id="FIX-2612-001",
        slug="foo",
        title="Scoped YYMM Fix",
    )
    with pytest.raises(SpecValidationError, match="already belongs to Spec 'FIX-2612-001'"):
        store.create_spec(
            kind=SpecKind.FIX,
            spec_id="FIX-2612",
            slug="001-foo",
            title="Colliding Dir Name",
        )
    assert store.get_spec("FIX-2612-001").title == "Scoped YYMM Fix"


def test_runtime_store_closes_connection_when_init_configuration_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "fail_init.db"
    captured_conns: list[sqlite3.Connection] = []

    def _failing_configure(self: RuntimeStore) -> None:
        captured_conns.append(self._conn)  # noqa: SLF001
        raise sqlite3.OperationalError("simulated init failure")

    monkeypatch.setattr(RuntimeStore, "_configure_connection", _failing_configure)
    with pytest.raises(sqlite3.OperationalError, match="simulated init failure"):
        RuntimeStore(db_path)

    assert len(captured_conns) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        captured_conns[0].execute("SELECT 1")


# ---------------------------------------------------------------------------
# 7. Schema v7 Migration Pinning & Writer Schema Guards (FIX-024)
# ---------------------------------------------------------------------------

_V6_PARENT_2F59664_TIMELINE_STEPS_DDL = """
CREATE TABLE timeline_steps (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    round_num INTEGER NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    output_excerpt TEXT NOT NULL DEFAULT '',
    diff_excerpt TEXT NOT NULL DEFAULT '',
    lessons_injected_json TEXT NOT NULL DEFAULT '[]',
    started_at TEXT NOT NULL,
    finished_at TEXT
)
"""

_V6_PARENT_F029481_SPECS_INDEX_DDL = """
CREATE TABLE specs_index (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    base_branch TEXT,
    promote_from TEXT,
    wait_for_branch_specs INTEGER NOT NULL DEFAULT 1,
    merge_strategy TEXT,
    integration_review INTEGER NOT NULL DEFAULT 1,
    base_sync_strategy TEXT NOT NULL DEFAULT 'trial_merge',
    spec_review INTEGER NOT NULL,
    spec_approved INTEGER NOT NULL,
    depends_on_json TEXT NOT NULL,
    allowed_paths_json TEXT NOT NULL,
    authorized_protected_paths_json TEXT NOT NULL,
    verify_cmd TEXT,
    owner TEXT,
    reviewers_json TEXT NOT NULL DEFAULT '[]',
    dispatch_mode TEXT NOT NULL DEFAULT 'any',
    coding_timeout_sec INTEGER,
    review_timeout_sec INTEGER,
    max_coding_continuations INTEGER,
    coding_model TEXT,
    coding_effort TEXT,
    review_model TEXT,
    review_effort TEXT,
    file_path TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    body_markdown TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


def _extract_logical_schema(db_path: Path) -> dict[str, Any]:
    """Return a logical schema snapshot independent of physical column order."""
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        tables = sorted(
            str(r["name"])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        schema: dict[str, Any] = {}
        for table in tables:
            columns = {
                str(r["name"]): (
                    str(r["type"]),
                    int(r["notnull"]),
                    None if r["dflt_value"] is None else str(r["dflt_value"]),
                    int(r["pk"]),
                )
                for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            foreign_keys = {
                (
                    str(r["table"]),
                    str(r["from"]),
                    str(r["to"]),
                    str(r["on_update"]),
                    str(r["on_delete"]),
                    str(r["match"]),
                )
                for r in conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
            }
            explicit_indexes: dict[str, tuple[int, int, tuple[str, ...]]] = {}
            auto_indexes: set[tuple[int, str, int, tuple[str, ...]]] = set()
            for idx in conn.execute(f"PRAGMA index_list({table})").fetchall():
                idx_name = str(idx["name"])
                idx_cols = tuple(
                    str(c["name"])
                    for c in conn.execute(f"PRAGMA index_info({idx_name})").fetchall()
                )
                if str(idx["origin"]) == "c":
                    explicit_indexes[idx_name] = (
                        int(idx["unique"]),
                        int(idx["partial"]),
                        idx_cols,
                    )
                else:
                    auto_indexes.add(
                        (
                            int(idx["unique"]),
                            str(idx["origin"]),
                            int(idx["partial"]),
                            idx_cols,
                        )
                    )
            schema[table] = {
                "columns": columns,
                "foreign_keys": foreign_keys,
                "explicit_indexes": explicit_indexes,
                "auto_indexes": auto_indexes,
            }
        return schema
    finally:
        conn.close()


def _build_authentic_v6_db(
    db_path: Path,
    parent: Literal["2f59664", "f029481"],
) -> None:
    """Create a disposable v6 DB matching merge `e004a76` parent `2f59664` or `f029481`."""
    with RuntimeStore(db_path):
        pass

    raw = sqlite3.connect(str(db_path))
    try:
        raw.execute("PRAGMA foreign_keys = OFF;")
        if parent == "2f59664":
            raw.execute("DROP TABLE timeline_steps")
            raw.execute(_V6_PARENT_2F59664_TIMELINE_STEPS_DDL)
            raw.execute("CREATE INDEX idx_steps_run_seq ON timeline_steps(run_id, seq)")
            raw.execute(
                """
                INSERT INTO specs_index (
                    id, slug, title, kind, status, target_branch,
                    spec_review, spec_approved, depends_on_json,
                    allowed_paths_json, authorized_protected_paths_json,
                    verify_cmd, fast_verify_cmd, owner,
                    file_path, archived, body_markdown, updated_at
                ) VALUES (
                    'FIX-024', 'v6-sentinel', 'Sentinel v6 Spec', 'fix', 'ready', 'main',
                    0, 0, '[]', '["forgecruise/store.py"]', '[]',
                    'pytest -q', 'pytest -q tests/unit/test_fast.py', 'dennis',
                    'specs/active/FIX-024-v6-sentinel/spec.md', 0, '## Goal\nSentinel.\n',
                    '2026-12-26T16:00:00Z'
                )
                """
            )
        else:
            raw.execute("DROP TABLE specs_index")
            raw.execute(_V6_PARENT_F029481_SPECS_INDEX_DDL)
            raw.execute("CREATE INDEX idx_specs_index_owner ON specs_index(owner)")
            raw.execute(
                """
                INSERT INTO specs_index (
                    id, slug, title, kind, status, target_branch,
                    spec_review, spec_approved, depends_on_json,
                    allowed_paths_json, authorized_protected_paths_json,
                    verify_cmd, owner,
                    file_path, archived, body_markdown, updated_at
                ) VALUES (
                    'FIX-024', 'v6-sentinel', 'Sentinel v6 Spec', 'fix', 'ready', 'main',
                    0, 0, '[]', '["forgecruise/store.py"]', '[]',
                    'pytest -q', 'dennis',
                    'specs/active/FIX-024-v6-sentinel/spec.md', 0, '## Goal\nSentinel.\n',
                    '2026-12-26T16:00:00Z'
                )
                """
            )

        raw.execute(
            """
            INSERT INTO runs (
                id, spec_id, phase, stage, branch_name, target_branch,
                head_sha, started_at, updated_at
            ) VALUES (
                'run-001', 'FIX-024', 'coding', 'full', 'fc/FIX-024-v6-sentinel', 'main',
                'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                '2026-12-26T16:01:00Z', '2026-12-26T16:02:00Z'
            )
            """
        )
        raw.execute("UPDATE run_counters SET value = 1 WHERE name = 'run'")

        if parent == "2f59664":
            raw.execute(
                """
                INSERT INTO timeline_steps (
                    id, run_id, seq, round_num, kind, status, summary,
                    duration_ms, started_at, finished_at
                ) VALUES (
                    'step-unknown-zero', 'run-001', 1, 0, 'coding', 'failed',
                    'Legacy zero duration without measurement flag',
                    0, '2026-12-26T16:01:00Z', '2026-12-26T16:01:00Z'
                )
                """
            )
            raw.execute(
                """
                INSERT INTO timeline_steps (
                    id, run_id, seq, round_num, kind, status, summary,
                    duration_ms, started_at, finished_at
                ) VALUES (
                    'step-legacy-verify', 'run-001', 2, 0, 'verify', 'passed',
                    'Legacy verify duration',
                    420, '2026-12-26T16:01:10Z', '2026-12-26T16:01:11Z'
                )
                """
            )
        else:
            raw.execute(
                """
                INSERT INTO timeline_steps (
                    id, run_id, seq, round_num, kind, status, summary,
                    duration_ms, started_at, finished_at,
                    outcome_code, continuation_index, local_exit_code,
                    remote_checks_status, duration_measured
                ) VALUES (
                    'step-unknown-zero', 'run-001', 1, 0, 'coding', 'failed',
                    'Unknown zero duration (NULL duration_measured)',
                    0, '2026-12-26T16:01:00Z', '2026-12-26T16:01:00Z',
                    NULL, NULL, NULL, NULL, NULL
                )
                """
            )
            raw.execute(
                """
                INSERT INTO timeline_steps (
                    id, run_id, seq, round_num, kind, status, summary,
                    duration_ms, started_at, finished_at,
                    outcome_code, continuation_index, local_exit_code,
                    remote_checks_status, duration_measured
                ) VALUES (
                    'step-measured-zero', 'run-001', 2, 0, 'verify', 'passed',
                    'Measured instant verify (0ms, duration_measured=1)',
                    0, '2026-12-26T16:01:10Z', '2026-12-26T16:01:10Z',
                    'passed', 2, 0, 'passed', 1
                )
                """
            )

        raw.execute("PRAGMA foreign_keys = ON;")
        assert raw.execute("PRAGMA foreign_key_check;").fetchall() == []
        raw.execute("PRAGMA user_version = 6;")
        raw.commit()
    finally:
        raw.close()


@pytest.mark.parametrize("parent", ["2f59664", "f029481"])
def test_v6_parent_shapes_ro_intact_upgrade_logical_parity_and_idempotency(
    tmp_path: Path,
    parent: Literal["2f59664", "f029481"],
) -> None:
    db_path = tmp_path / f"v6_{parent}.db"
    fresh_v7_path = tmp_path / f"fresh_v7_{parent}.db"
    _build_authentic_v6_db(db_path, parent)
    with RuntimeStore(fresh_v7_path):
        pass

    # Confirm pre-migration v6 column shape matches the authentic parent layout.
    pre_schema = _extract_logical_schema(db_path)
    if parent == "2f59664":
        assert "fast_verify_cmd" in pre_schema["specs_index"]["columns"]
        for col_name, _ in _V7_COLUMNS["timeline_steps"]:
            assert col_name not in pre_schema["timeline_steps"]["columns"]
    else:
        assert "fast_verify_cmd" not in pre_schema["specs_index"]["columns"]
        for col_name, _ in _V7_COLUMNS["timeline_steps"]:
            assert col_name in pre_schema["timeline_steps"]["columns"]

    # 1. Read-only inspection reads sentinels accurately and leaves v6 completely intact.
    with RuntimeStore(db_path, read_only=True) as ro:
        assert ro.schema_version() == 6
        executed_sql: list[str] = []
        ro._conn.set_trace_callback(executed_sql.append)  # noqa: SLF001
        spec_ro = ro.get_indexed_spec("FIX-024")
        run_ro = ro.get_run("run-001")
        steps_ro = ro.list_steps("run-001")
        ro._conn.set_trace_callback(None)  # noqa: SLF001

        assert spec_ro is not None
        assert spec_ro.verify_cmd == "pytest -q"
        if parent == "2f59664":
            assert spec_ro.fast_verify_cmd == "pytest -q tests/unit/test_fast.py"
        else:
            assert spec_ro.fast_verify_cmd is None
        assert run_ro is not None and run_ro.spec_id == "FIX-024"
        assert len(steps_ro) == 2
        assert steps_ro[0].duration_ms == 0
        assert steps_ro[0].duration_measured is False
        if parent == "f029481":
            assert steps_ro[1].duration_ms == 0
            assert steps_ro[1].duration_measured is True
            assert steps_ro[1].outcome_code == StepOutcomeCode.PASSED.value
            assert steps_ro[1].continuation_index == 2
            assert steps_ro[1].local_exit_code == 0
            assert steps_ro[1].remote_checks_status == CheckStatus.PASSED

        assert all(
            not any(
                kw in sql.upper()
                for kw in ("CREATE ", "ALTER ", "INSERT ", "UPDATE ", "BEGIN", "USER_VERSION =")
            )
            for sql in executed_sql
        )

    ro_check = open_readonly_runtime_store(db_path)
    assert ro_check.status == "migration_required"
    assert ro_check.error is not None and "v6" in ro_check.error
    raw_verify = sqlite3.connect(str(db_path))
    try:
        assert int(raw_verify.execute("PRAGMA user_version;").fetchone()[0]) == 6
    finally:
        raw_verify.close()

    # 2. Writer upgrade reaches v7, preserves sentinel rows, and matches fresh v7 logical schema.
    with RuntimeStore(db_path) as upgraded:
        assert upgraded.schema_version() == LATEST_SCHEMA_VERSION
        spec_v7 = upgraded.get_indexed_spec("FIX-024")
        run_v7 = upgraded.get_run("run-001")
        steps_v7 = upgraded.list_steps("run-001")

        assert spec_v7 is not None
        assert spec_v7.verify_cmd == "pytest -q"
        assert run_v7 is not None and run_v7.head_sha == "a" * 40
        assert len(steps_v7) == 2

        if parent == "2f59664":
            assert spec_v7.fast_verify_cmd == "pytest -q tests/unit/test_fast.py"
            assert steps_v7[0].id == "step-unknown-zero"
            assert steps_v7[0].duration_ms == 0
            assert steps_v7[0].duration_measured is False
            assert steps_v7[0].outcome_code is None
            assert steps_v7[1].id == "step-legacy-verify"
            assert steps_v7[1].duration_ms == 420
            assert steps_v7[1].duration_measured is False

            # Adding a newly measured 0ms step preserves distinction from legacy NULL.
            upgraded.add_step(
                TimelineStep(
                    id="step-measured-zero-post-v7",
                    run_id="run-001",
                    round_num=1,
                    kind=StepKind.VERIFY,
                    status=StepStatus.PASSED,
                    summary="Measured 0ms after v7 upgrade",
                    duration_ms=0,
                    outcome_code=StepOutcomeCode.PASSED.value,
                    continuation_index=1,
                    local_exit_code=0,
                    remote_checks_status=CheckStatus.PASSED,
                    duration_measured=True,
                )
            )
            raw_flags = dict(
                upgraded._conn.execute(  # noqa: SLF001
                    "SELECT id, duration_measured FROM timeline_steps"
                ).fetchall()
            )
            assert raw_flags["step-unknown-zero"] is None
            assert raw_flags["step-measured-zero-post-v7"] == 1
            after_steps = {s.id: s for s in upgraded.list_steps("run-001")}
            assert after_steps["step-unknown-zero"].duration_measured is False
            assert after_steps["step-measured-zero-post-v7"].duration_measured is True
        else:
            assert spec_v7.fast_verify_cmd is None
            assert steps_v7[0].id == "step-unknown-zero"
            assert steps_v7[0].duration_ms == 0
            assert steps_v7[0].duration_measured is False
            assert steps_v7[0].outcome_code is None
            assert steps_v7[1].id == "step-measured-zero"
            assert steps_v7[1].duration_ms == 0
            assert steps_v7[1].duration_measured is True
            assert steps_v7[1].outcome_code == StepOutcomeCode.PASSED.value
            assert steps_v7[1].continuation_index == 2
            assert steps_v7[1].local_exit_code == 0
            assert steps_v7[1].remote_checks_status == CheckStatus.PASSED

            raw_flags = dict(
                upgraded._conn.execute(  # noqa: SLF001
                    "SELECT id, duration_measured FROM timeline_steps"
                ).fetchall()
            )
            assert raw_flags["step-unknown-zero"] is None
            assert raw_flags["step-measured-zero"] == 1

            # Reconciled fast_verify_cmd column is now writable.
            upgraded.upsert_spec(
                spec_v7.model_copy(update={"fast_verify_cmd": "pytest -q tests/unit/test_v7.py"})
            )
            reloaded = upgraded.get_indexed_spec("FIX-024")
            assert reloaded is not None
            assert reloaded.fast_verify_cmd == "pytest -q tests/unit/test_v7.py"

    # 3. Logical schema parity with a fresh v7 DB (independent of physical column order).
    assert _extract_logical_schema(db_path) == _extract_logical_schema(fresh_v7_path)
    if parent == "f029481":
        # Verify physical column order genuinely differs (ALTER TABLE appended fast_verify_cmd).
        with sqlite3.connect(str(db_path)) as c_mig, sqlite3.connect(str(fresh_v7_path)) as c_new:
            mig_cols = [str(r[1]) for r in c_mig.execute("PRAGMA table_info(specs_index)")]
            new_cols = [str(r[1]) for r in c_new.execute("PRAGMA table_info(specs_index)")]
            assert mig_cols != new_cols
            assert set(mig_cols) == set(new_cols)

    # 4. Repeated writer opens are idempotent.
    with RuntimeStore(db_path) as reopened:
        assert reopened.schema_version() == LATEST_SCHEMA_VERSION
        reopened._migrate_schema()  # noqa: SLF001
        assert reopened.schema_version() == LATEST_SCHEMA_VERSION

    # 5. Concurrent writer opens on a fresh authentic v6 DB upgrade idempotently without errors.
    concurrent_v6_path = tmp_path / f"v6_concurrent_{parent}.db"
    _build_authentic_v6_db(concurrent_v6_path, parent)

    def _concurrent_open(_idx: int) -> tuple[int, str]:
        with RuntimeStore(concurrent_v6_path) as st:
            spec = st.get_indexed_spec("FIX-024")
            assert spec is not None
            return st.schema_version(), spec.title

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_concurrent_open, range(8)))

    assert results == [(LATEST_SCHEMA_VERSION, "Sentinel v6 Spec")] * 8
    assert _extract_logical_schema(concurrent_v6_path) == _extract_logical_schema(fresh_v7_path)


def test_v7_current_writer_fast_path_is_readonly_and_rejects_incompatible_schemas(
    tmp_path: Path,
) -> None:
    # 1. Current valid v7 fast path takes no write lock and issues zero writes/DDL.
    valid_path = tmp_path / "valid_v7.db"
    with RuntimeStore(valid_path):
        pass

    lock_holder = sqlite3.connect(str(valid_path), isolation_level=None)
    try:
        lock_holder.execute("BEGIN IMMEDIATE")
        with RuntimeStore(valid_path) as fast_writer:
            assert fast_writer.schema_version() == LATEST_SCHEMA_VERSION
            traced_sql: list[str] = []
            fast_writer._conn.set_trace_callback(traced_sql.append)  # noqa: SLF001
            fast_writer._migrate_schema()  # noqa: SLF001
            fast_writer._conn.set_trace_callback(None)  # noqa: SLF001
            assert all(
                not any(
                    kw in sql.upper()
                    for kw in (
                        "BEGIN",
                        "CREATE ",
                        "ALTER ",
                        "INSERT ",
                        "UPDATE ",
                        "USER_VERSION =",
                    )
                )
                for sql in traced_sql
            )
    finally:
        lock_holder.execute("ROLLBACK")
        lock_holder.close()

    # 2. Newer schema version (> LATEST_SCHEMA_VERSION) is rejected with observed & expected info.
    newer_path = tmp_path / "newer_v8.db"
    with RuntimeStore(newer_path):
        pass
    future_ver = LATEST_SCHEMA_VERSION + 1
    with sqlite3.connect(str(newer_path)) as raw:
        raw.execute(f"PRAGMA user_version = {future_ver};")
        raw.commit()

    with pytest.raises(sqlite3.DatabaseError) as newer_exc:
        RuntimeStore(newer_path)
    msg = str(newer_exc.value)
    assert f"v{future_ver}" in msg
    assert f"v{LATEST_SCHEMA_VERSION}" in msg

    # Read-only inspection remains unaffected on the newer DB and version stays untouched.
    with RuntimeStore(newer_path, read_only=True) as ro_newer:
        assert ro_newer.schema_version() == future_ver

    # 3. Current v7 missing reconciled column in `specs_index` is rejected explicitly.
    missing_spec_col = tmp_path / "v7_missing_fast_verify.db"
    _build_authentic_v6_db(missing_spec_col, "f029481")
    with sqlite3.connect(str(missing_spec_col)) as raw:
        raw.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION};")
        raw.commit()

    with pytest.raises(sqlite3.DatabaseError, match=r"specs_index\.fast_verify_cmd"):
        RuntimeStore(missing_spec_col)

    # 4. Current v7 missing reconciled columns in `timeline_steps` is rejected explicitly.
    missing_step_cols = tmp_path / "v7_missing_step_cols.db"
    _build_authentic_v6_db(missing_step_cols, "2f59664")
    with sqlite3.connect(str(missing_step_cols)) as raw:
        raw.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION};")
        raw.commit()

    with pytest.raises(sqlite3.DatabaseError) as step_col_exc:
        RuntimeStore(missing_step_cols)
    for col_name, _ in _V7_COLUMNS["timeline_steps"]:
        assert f"timeline_steps.{col_name}" in str(step_col_exc.value)

    # 5. Current v7 missing a required table altogether is rejected explicitly.
    for dropped_table in ("timeline_steps", "specs_index"):
        missing_table_path = tmp_path / f"v7_missing_{dropped_table}.db"
        with RuntimeStore(missing_table_path):
            pass
        with sqlite3.connect(str(missing_table_path)) as raw:
            raw.execute("PRAGMA foreign_keys = OFF;")
            raw.execute(f"DROP TABLE {dropped_table}")
            raw.commit()
        with pytest.raises(sqlite3.DatabaseError, match=dropped_table):
            RuntimeStore(missing_table_path)


def test_writer_handles_competing_schema_advance_between_version_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_write_tx = RuntimeStore._write_tx  # noqa: SLF001

    # 1. Competing writer advances v6 -> v8 (> LATEST_SCHEMA_VERSION) before BEGIN IMMEDIATE.
    db_newer = tmp_path / "race_newer.db"
    _build_authentic_v6_db(db_newer, "2f59664")
    future_ver = LATEST_SCHEMA_VERSION + 1
    bumped = False

    def _race_to_newer(self: RuntimeStore) -> Any:
        nonlocal bumped
        if not bumped and self.db_path == db_newer:
            bumped = True
            with sqlite3.connect(str(db_newer)) as comp:
                comp.execute(f"PRAGMA user_version = {future_ver};")
                comp.commit()
        return orig_write_tx(self)

    monkeypatch.setattr(RuntimeStore, "_write_tx", _race_to_newer)
    with pytest.raises(sqlite3.DatabaseError) as race_newer_exc:
        RuntimeStore(db_newer)
    assert bumped is True
    assert f"v{future_ver}" in str(race_newer_exc.value)
    assert f"v{LATEST_SCHEMA_VERSION}" in str(race_newer_exc.value)
    with sqlite3.connect(str(db_newer)) as verify:
        assert int(verify.execute("PRAGMA user_version;").fetchone()[0]) == future_ver

    # 2. Competing writer stamps corrupt v7 (missing columns) before BEGIN IMMEDIATE.
    db_corrupt_v7 = tmp_path / "race_corrupt_v7.db"
    _build_authentic_v6_db(db_corrupt_v7, "2f59664")
    stamped_corrupt = False

    def _race_to_corrupt_v7(self: RuntimeStore) -> Any:
        nonlocal stamped_corrupt
        if not stamped_corrupt and self.db_path == db_corrupt_v7:
            stamped_corrupt = True
            with sqlite3.connect(str(db_corrupt_v7)) as comp:
                comp.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION};")
                comp.commit()
        return orig_write_tx(self)

    monkeypatch.setattr(RuntimeStore, "_write_tx", _race_to_corrupt_v7)
    with pytest.raises(sqlite3.DatabaseError, match=r"timeline_steps\.duration_measured"):
        RuntimeStore(db_corrupt_v7)
    assert stamped_corrupt is True

    # 3. Competing writer cleanly completes v6 -> v7 before BEGIN IMMEDIATE.
    db_clean_v7 = tmp_path / "race_clean_v7.db"
    _build_authentic_v6_db(db_clean_v7, "f029481")
    upgraded_by_peer = False

    def _race_to_clean_v7(self: RuntimeStore) -> Any:
        nonlocal upgraded_by_peer
        if not upgraded_by_peer and self.db_path == db_clean_v7:
            upgraded_by_peer = True
            monkeypatch.setattr(RuntimeStore, "_write_tx", orig_write_tx)
            with RuntimeStore(db_clean_v7) as peer:
                assert peer.schema_version() == LATEST_SCHEMA_VERSION
        return orig_write_tx(self)

    monkeypatch.setattr(RuntimeStore, "_write_tx", _race_to_clean_v7)
    with RuntimeStore(db_clean_v7) as follower:
        assert upgraded_by_peer is True
        assert follower.schema_version() == LATEST_SCHEMA_VERSION
        assert follower.get_indexed_spec("FIX-024") is not None


def test_v6_to_v7_migration_rollback_on_injected_failure_and_postcondition_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_ensure_columns = RuntimeStore._ensure_columns  # noqa: SLF001

    # 1. Injected failure after partial ALTER TABLE DDL rolls back DDL, version, and preserves data.
    db_crash = tmp_path / "v6_injected_crash.db"
    _build_authentic_v6_db(db_crash, "2f59664")
    pre_schema = _extract_logical_schema(db_crash)

    def _fail_mid_v7(
        self: RuntimeStore,
        table: str,
        columns: tuple[tuple[str, str], ...],
    ) -> None:
        if self.db_path == db_crash and table == "timeline_steps":
            orig_ensure_columns(self, table, columns[:1])
            raise RuntimeError("injected failure before v7 version advance")
        orig_ensure_columns(self, table, columns)

    monkeypatch.setattr(RuntimeStore, "_ensure_columns", _fail_mid_v7)
    with pytest.raises(RuntimeError, match="injected failure before v7 version advance"):
        RuntimeStore(db_crash)

    assert _extract_logical_schema(db_crash) == pre_schema
    with RuntimeStore(db_crash, read_only=True) as ro_after_crash:
        assert ro_after_crash.schema_version() == 6
        spec = ro_after_crash.get_indexed_spec("FIX-024")
        assert spec is not None and spec.fast_verify_cmd == "pytest -q tests/unit/test_fast.py"
        assert ro_after_crash.get_run("run-001") is not None
        assert [s.id for s in ro_after_crash.list_steps("run-001")] == [
            "step-unknown-zero",
            "step-legacy-verify",
        ]

    # 2. Pre-commit _V7_COLUMNS postcondition rejects partial DDL and rolls back before commit.
    db_partial = tmp_path / "v6_partial_postcondition.db"
    _build_authentic_v6_db(db_partial, "2f59664")
    pre_partial_schema = _extract_logical_schema(db_partial)

    def _omit_last_v7_col(
        self: RuntimeStore,
        table: str,
        columns: tuple[tuple[str, str], ...],
    ) -> None:
        if self.db_path == db_partial and table == "timeline_steps":
            orig_ensure_columns(self, table, columns[:-1])
            return
        orig_ensure_columns(self, table, columns)

    monkeypatch.setattr(RuntimeStore, "_ensure_columns", _omit_last_v7_col)
    with pytest.raises(sqlite3.DatabaseError, match=r"timeline_steps\.duration_measured"):
        RuntimeStore(db_partial)

    assert _extract_logical_schema(db_partial) == pre_partial_schema
    with RuntimeStore(db_partial, read_only=True) as ro_after_partial:
        assert ro_after_partial.schema_version() == 6
        assert [s.id for s in ro_after_partial.list_steps("run-001")] == [
            "step-unknown-zero",
            "step-legacy-verify",
        ]


def test_v7_migration_pins_literal_version_under_simulated_future_schema_bump(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_latest = LATEST_SCHEMA_VERSION
    simulated_latest = real_latest + 1
    future_beyond = real_latest + 2
    monkeypatch.setattr(store_mod, "LATEST_SCHEMA_VERSION", simulated_latest)

    parents: tuple[Literal["2f59664", "f029481"], ...] = ("2f59664", "f029481")
    for parent in parents:
        db_path = tmp_path / f"v6_future_bump_{parent}.db"
        _build_authentic_v6_db(db_path, parent)

        with RuntimeStore(db_path) as store:
            # Must stamp literal real_latest rather than simulated_latest.
            assert store.schema_version() == real_latest
            spec = store.get_indexed_spec("FIX-024")
            assert spec is not None and spec.verify_cmd == "pytest -q"
            assert len(store.list_steps("run-001")) == 2

        # All _V7_COLUMNS exist in their target tables alongside v8 spec_controls & v9 research.
        schema = _extract_logical_schema(db_path)
        for table, cols in _V7_COLUMNS.items():
            for col_name, _ in cols:
                assert col_name in schema[table]["columns"]
        assert "spec_controls" in schema
        assert "research_attempts" in schema

    # Valid DB stamped at simulated_latest opens cleanly; future_beyond > simulated_latest fails.
    sim_path = tmp_path / f"future_v{simulated_latest}.db"
    with RuntimeStore(sim_path):
        pass
    with sqlite3.connect(str(sim_path)) as raw:
        raw.execute(f"PRAGMA user_version = {simulated_latest};")
        raw.commit()
    with RuntimeStore(sim_path) as store_sim:
        assert store_sim.schema_version() == simulated_latest

    beyond_path = tmp_path / f"future_v{future_beyond}.db"
    with RuntimeStore(beyond_path):
        pass
    with sqlite3.connect(str(beyond_path)) as raw:
        raw.execute(f"PRAGMA user_version = {future_beyond};")
        raw.commit()

    with pytest.raises(sqlite3.DatabaseError) as beyond_exc:
        RuntimeStore(beyond_path)
    assert f"v{future_beyond}" in str(beyond_exc.value)
    assert f"v{simulated_latest}" in str(beyond_exc.value)


def _build_authentic_v7_db(db_path: Path) -> None:
    """Create a real v7 database (no `spec_controls` table, no `request_id`/`actor` columns)."""
    _build_authentic_v6_db(db_path, "f029481")
    raw = sqlite3.connect(str(db_path))
    try:
        raw.execute("ALTER TABLE specs_index ADD COLUMN fast_verify_cmd TEXT")
        raw.execute(
            """
            INSERT INTO control_intents (
                kind, spec_id, payload_json, status, created_at
            ) VALUES ('retry', 'FIX-024', '{}', 'pending', '2026-12-26T16:02:00Z')
            """
        )
        raw.execute("PRAGMA user_version = 7;")
        raw.commit()
    finally:
        raw.close()


def test_v7_to_v8_migration_ro_fallback_and_schema_guards(tmp_path: Path) -> None:
    v7_path = tmp_path / "authentic_v7.db"
    fresh_v8_path = tmp_path / "fresh_v8.db"
    _build_authentic_v7_db(v7_path)
    with RuntimeStore(fresh_v8_path):
        pass

    # 1. Read-only mode=ro on v7 DB falls back cleanly without migrating or mutating schema.
    with RuntimeStore(v7_path, read_only=True) as ro:
        assert ro.schema_version() == 7
        controls = ro.get_spec_controls("FIX-024")
        assert controls.held is False
        assert controls.hold_reason is None
        assert controls.forced_verify_profile is None
        assert ro.get_intent_by_request_id(ControlIntentKind.HOLD, "FIX-024", "req-1") is None
        pending = ro.list_pending_intents()
        assert len(pending) == 1
        assert pending[0].spec_id == "FIX-024"
        assert pending[0].request_id is None
        assert pending[0].actor is None
        assert ro.has_pending_control_intent("FIX-024", (ControlIntentKind.RETRY,)) is True
        assert ro.has_pending_control_intent("FIX-024", (ControlIntentKind.HOLD,)) is False

    with sqlite3.connect(str(v7_path)) as verify_ro:
        assert int(verify_ro.execute("PRAGMA user_version;").fetchone()[0]) == 7

    # 2. Writer upgrades v7 -> latest, preserves existing intents, and matches fresh schema.
    with RuntimeStore(v7_path) as upgraded:
        assert upgraded.schema_version() == LATEST_SCHEMA_VERSION
        pending_after = upgraded.list_pending_intents()
        assert len(pending_after) == 1 and pending_after[0].spec_id == "FIX-024"
        assert upgraded.get_spec_controls("FIX-024").held is False

    assert _extract_logical_schema(v7_path) == _extract_logical_schema(fresh_v8_path)

    # 3. Corrupt v8 DB missing `spec_controls` or `idx_control_intents_request_id` is rejected.
    for drop_sql, expected_fragment in (
        ("DROP TABLE spec_controls", "spec_controls"),
        ("DROP INDEX idx_control_intents_request_id", "idx_control_intents_request_id"),
    ):
        corrupt_path = tmp_path / f"corrupt_{expected_fragment}.db"
        with RuntimeStore(corrupt_path):
            pass
        with sqlite3.connect(str(corrupt_path)) as raw:
            raw.execute(drop_sql)
            raw.commit()
        with pytest.raises(sqlite3.DatabaseError, match=expected_fragment):
            RuntimeStore(corrupt_path)
