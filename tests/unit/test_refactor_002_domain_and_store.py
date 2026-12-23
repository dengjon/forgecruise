"""Unit and regression tests for REFACTOR-002 declarative config, locked SpecStore,
transactional RuntimeStore, projections, and isolated LocalPrStore."""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest
import yaml
from forgecruise import config as config_mod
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
    StepStatus,
    TimelineStep,
    compute_spec_sha,
)
from forgecruise.projections import build_spec_views
from forgecruise.specs import (
    FilesystemSpecStore,
    SpecValidationError,
    parse_spec_markdown,
    render_spec_markdown,
    slugify,
)
from forgecruise.store import LATEST_SCHEMA_VERSION, SSE_QUEUE_MAXSIZE, RuntimeStore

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
        orca=OrcaConfig(coding_agent="codex", cli_bin="orca-ws", setup_policy="run"),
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
                # Explicit null clears nested orca.cli_bin while keeping orca.coding_agent
                "orca": {"cli_bin": None, "turn_timeout_sec": 300},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    ctx_base = load_workspace_project_context(ws_root, "svc", apply_overrides=False)
    assert ctx_base.config.coding_model == "gemini-pro"
    assert ctx_base.config.antigravity_model == "gemini-pro"
    assert ctx_base.config.coding_effort == ReasoningEffort.HIGH
    assert ctx_base.config.review_model == "gpt-5"
    assert ctx_base.config.review_antigravity_model == "gpt-5"
    assert ctx_base.config.converge_model == "claude-opus"
    assert ctx_base.config.converge_antigravity_model == "claude-opus"
    assert ctx_base.config.review_policy.skeptic_verifier_model == "gemini-flash"
    assert ctx_base.config.review_policy.skeptic_verifier_antigravity_model == "gemini-flash"
    assert ctx_base.config.review_policy.skeptic_verifier_effort == ReasoningEffort.LOW
    assert ctx_base.config.orca is not None
    assert ctx_base.config.orca.coding_agent == "codex"
    assert ctx_base.config.orca.cli_bin is None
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
    assert ctx_local.config.review_policy.require_evidence_trace is False  # reset to defaults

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

    # Legacy *_antigravity_model keys rejected with actionable ConfigError
    for old_key, expected_hint in (
        ("antigravity_model", "coding_model"),
        ("review_antigravity_model", "review_model"),
        ("converge_antigravity_model", "converge_model"),
    ):
        local_overrides_path(tmp_path).write_text(
            yaml.safe_dump({old_key: "gemini-2.5-pro"}), encoding="utf-8"
        )
        with pytest.raises(ConfigError, match=expected_hint):
            load_config(tmp_path, env={})

    local_overrides_path(tmp_path).write_text(
        yaml.safe_dump({"review_policy": {"skeptic_verifier_antigravity_model": "gemini-low"}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="skeptic_verifier_model"):
        load_config(tmp_path, env={})

    # Legacy env var rejected
    local_overrides_path(tmp_path).unlink()
    with pytest.raises(ConfigError, match=ENV_CODING_MODEL):
        load_config(tmp_path, env={"FORGECRUISE_ANTIGRAVITY_MODEL": "gemini-pro"})

    # Deprecated orca.review_* fields rejected
    for deprecated_orca_key in ("review_agent", "review_model", "review_effort"):
        with pytest.raises(ConfigError, match=f"orca.{deprecated_orca_key}"):
            OrcaConfig.model_validate({deprecated_orca_key: "codex"})
        local_overrides_path(tmp_path).write_text(
            yaml.safe_dump({"orca": {deprecated_orca_key: "codex"}}), encoding="utf-8"
        )
        with pytest.raises(ConfigError, match=f"orca.{deprecated_orca_key}"):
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
