"""Unit tests for config, unified Spec contracts, protocol invariants, and SQLite WAL store."""

from __future__ import annotations

import asyncio
import inspect
import sqlite3
from pathlib import Path

import pytest
import yaml
from forgecruise.config import (
    ENV_CODING_EFFORT,
    ENV_CODING_MODEL,
    ENV_CODING_TIMEOUT_SEC,
    ENV_CONVERGE_EFFORT,
    ENV_CONVERGE_MODEL,
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    ENV_HANDOFF_MODE,
    ENV_HOST,
    ENV_HOST_ID,
    ENV_MAX_CODING_CONTINUATIONS,
    ENV_OWNER,
    ENV_REVIEW_EFFORT,
    ENV_REVIEW_MODEL,
    ENV_REVIEW_TIMEOUT_SEC,
    ENV_RUNNER,
    ENV_SPEC_SCOPE,
    ENV_VERIFY_TIMEOUT_SEC,
    ENV_WORKER_ROLE,
    ApprovalPolicyConfig,
    ConfigError,
    GitHubAppConfig,
    HandoffMode,
    HostAuthConfig,
    HostKind,
    LocalOverridesConfig,
    PrCreationMode,
    ProjectConfig,
    PrReportConfig,
    ReviewPolicyConfig,
    RunnerKind,
    SpecIdStrategy,
    WorkerRole,
    WorkspaceConfig,
    load_config,
    load_workspace_project_context,
    local_overrides_path,
    project_config_path,
    project_dir_path,
    runtime_db_path,
    save_config,
    save_project_config,
    save_workspace_config,
    specs_root_path,
)
from forgecruise.models import (
    SPEC_ID_PATTERN,
    BaseSyncStrategy,
    DispatchMode,
    FindingDisposition,
    FindingSeverity,
    MergeStrategy,
    NeedsHumanGate,
    ReasoningEffort,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewScopePolicy,
    RunPhase,
    RunRecord,
    SpecKind,
    SpecStatus,
    StepKind,
    StepStatus,
    TimelineStep,
    compute_spec_sha,
)
from forgecruise.ports import AgentRunner
from forgecruise.specs import (
    FilesystemSpecStore,
    SpecNotFoundError,
    SpecValidationError,
    parse_spec_markdown,
    render_spec_markdown,
    resolve_spec_scope,
)
from forgecruise.specs import compute_spec_sha as specs_compute_spec_sha
from forgecruise.store import RuntimeStore


def test_project_config_roundtrip_and_protected_branch_matching(tmp_path: Path) -> None:
    repo = tmp_path / "workspace"
    repo.mkdir()

    with pytest.raises(ConfigError):
        load_config(repo)

    cfg = ProjectConfig(
        project_name="core-engine",
        default_branch="main",
        protected_branches=["main", "master", "release/*"],
        protected_paths=["./tests/", ".github/", ".forgecruise/"],
        max_concurrent_runs=3,
        max_autofix_rounds=2,
        runner=RunnerKind.MOCK,
        host=HostKind.LOCAL,
    )
    save_config(repo, cfg)
    loaded = load_config(repo)

    assert loaded.project_name == "core-engine"
    assert loaded.protected_paths == ["tests/", ".github/", ".forgecruise/"]
    assert loaded.is_protected_branch("main") is True
    assert loaded.is_protected_branch("release/2026.12") is True
    assert loaded.is_protected_branch("feat/stream-events") is False


def test_project_config_rejects_invalid_paths() -> None:
    with pytest.raises(ValueError, match="repository-relative"):
        ProjectConfig(protected_paths=["../outside"])

    with pytest.raises(ValueError, match="repository-relative"):
        ProjectConfig(spec_dir="/etc/specs")


def test_spec_markdown_defaults_and_roundtrip() -> None:
    feat_raw = """---
id: FEAT-001
title: Add structured run timeline endpoint
kind: feat
status: draft
target_branch: main
depends_on: []
allowed_paths:
  - forgecruise/api/
  - forgecruise/models.py
authorized_protected_paths: []
verify_cmd: null
---

## Goal
Expose structured run timeline data.
"""
    feat_spec = parse_spec_markdown(feat_raw, slug="timeline-endpoint")
    assert feat_spec.spec_review is True
    assert feat_spec.spec_approved is False

    fix_raw = feat_raw.replace("id: FEAT-001", "id: FIX-001").replace("kind: feat", "kind: fix")
    fix_spec = parse_spec_markdown(fix_raw, slug="fix-timeline")
    assert fix_spec.spec_review is False

    rendered = render_spec_markdown(feat_spec)
    reparsed = parse_spec_markdown(rendered, slug="timeline-endpoint")
    assert reparsed.id == "FEAT-001"
    assert reparsed.allowed_paths == ["forgecruise/api/", "forgecruise/models.py"]
    assert "## Goal" in reparsed.body_markdown


def test_spec_validation_rejects_self_dependency_and_path_escape() -> None:
    bad_dep = """---
id: FIX-002
title: Self cycle
kind: fix
depends_on: ["FIX-002"]
---

## Goal
Invalid self dependency.
"""
    with pytest.raises(SpecValidationError, match="cannot depend on itself"):
        parse_spec_markdown(bad_dep)

    bad_path = """---
id: FIX-003
title: Path escape
kind: fix
allowed_paths: ["../secrets"]
---

## Goal
Invalid path.
"""
    with pytest.raises(SpecValidationError, match="must not contain"):
        parse_spec_markdown(bad_path)


def test_filesystem_spec_store_lifecycle_and_cycle_detection(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)

    fix_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="sanitize-git-env",
        title="Sanitize git subprocess environment",
    )
    assert fix_spec.id == "FIX-001"
    assert fix_spec.spec_review is False

    # `fix` has spec_review=False -> transitions straight from draft to ready
    ready_fix = spec_store.mark_ready(fix_spec.id)
    assert ready_fix.status == SpecStatus.READY

    # `feat` has spec_review=True -> pauses at review_required until approved
    feat_spec = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="sse-broker",
        title="Add live SSE event broker",
        depends_on=[fix_spec.id],
    )
    assert feat_spec.id == "FEAT-001"
    assert feat_spec.spec_review is True

    gated_feat = spec_store.mark_ready(feat_spec.id)
    assert gated_feat.status == SpecStatus.REVIEW_REQUIRED

    approved_feat = spec_store.approve_spec(feat_spec.id)
    assert approved_feat.spec_approved is True
    assert approved_feat.status == SpecStatus.READY

    # Introduce a dependency cycle FIX-001 -> FEAT-001 -> FIX-001 and verify detection
    cyclic_fix = spec_store.get_spec("FIX-001").model_copy(update={"depends_on": ["FEAT-001"]})
    spec_store.save_spec(cyclic_fix)
    issues = spec_store.check_spec("FIX-001")
    assert any("Dependency cycle detected" in issue for issue in issues)

    # Restore clean graph and archive FIX-001
    clean_fix = cyclic_fix.model_copy(update={"depends_on": []})
    spec_store.save_spec(clean_fix)
    archived = spec_store.archive_spec("FIX-001")
    assert archived.archived is True
    assert archived.status == SpecStatus.MERGED
    assert "specs/archive/FIX-001-sanitize-git-env/spec.md" in archived.file_path
    assert not (temp_repo / "specs/active/FIX-001-sanitize-git-env").exists()

    with pytest.raises(SpecNotFoundError):
        spec_store.get_spec("FEAT-999")


def test_reviewer_epistemic_isolation_protocol_signature() -> None:
    coding_sig = inspect.signature(AgentRunner.run_coding)
    review_sig = inspect.signature(AgentRunner.run_review)

    assert "lessons" in coding_sig.parameters
    assert "lessons" not in review_sig.parameters
    assert "lessons" not in ReviewRequest.model_fields


def test_sqlite_wal_store_persistence_and_sse_broker(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    base_spec = spec_store.create_spec(kind=SpecKind.FIX, slug="wal-check", title="Verify WAL")
    feat_spec = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="gated-feature",
        title="Gated feature",
        depends_on=[base_spec.id],
    )
    feat_spec = spec_store.mark_ready(feat_spec.id)

    db_file = runtime_db_path(temp_repo)
    with RuntimeStore(db_file) as store:
        assert store.journal_mode() == "wal"
        store.sync_specs(spec_store.list_specs())

        run_id = store.next_run_id()
        assert run_id == "run-001"

        run = RunRecord(
            id=run_id,
            spec_id=base_spec.id,
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/FIX-001-wal-check",
            target_branch="main",
            autofix_round=2,
            needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
            status_reason="Protected target branch main requires human PR approval.",
            suggested_cli="forgecruise pr approve FIX-001",
            lessons_used=["LES-001"],
            changed_files=["app/service.py"],
            coding_ms=420,
            review_ms=310,
            verify_ms=190,
        )
        store.create_run(run)

        step = TimelineStep(
            id="step-001",
            run_id=run_id,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="Applied fix in worktree",
            duration_ms=420,
            lessons_injected=["LES-001"],
        )
        store.add_step(step)

        finding = ReviewFinding(
            id="find-001",
            run_id=run_id,
            round_num=0,
            severity=FindingSeverity.MINOR,
            category="style",
            file_path="app/service.py",
            line=2,
            title="Docstring suggestion",
            detail="Optional docstring clarification.",
        )
        store.add_findings([finding])

    # Reopen store from disk to verify durable state after restart
    with RuntimeStore(db_file) as reopened:
        detail = reopened.get_run_detail("run-001")
        assert detail is not None
        assert detail.phase == RunPhase.NEEDS_HUMAN
        assert detail.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert len(detail.steps) == 1
        assert detail.steps[0].lessons_injected == ["LES-001"]
        assert len(detail.findings) == 1
        assert detail.findings[0].severity == FindingSeverity.MINOR

        from forgecruise.projections import build_spec_views

        spec_store.set_status(base_spec.id, SpecStatus.NEEDS_HUMAN)
        views = build_spec_views(reopened, spec_store.list_specs())
        by_id = {view.id: view for view in views}
        assert by_id["FIX-001"].dependents == ["FEAT-001"]
        assert by_id["FIX-001"].active_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert by_id["FEAT-001"].unmet_dependencies == ["FIX-001"]
        assert by_id["FEAT-001"].active_gate == NeedsHumanGate.SPEC_REVIEW_REQUIRED

        async def _verify_sse() -> None:
            async with reopened.subscribe() as queue:
                emitted = reopened.append_event(
                    "run.needs_human",
                    "Awaiting human PR approval",
                    spec_id="FIX-001",
                    run_id="run-001",
                )
                received = await asyncio.wait_for(queue.get(), timeout=1.0)
                assert received.id == emitted.id
                assert received.event_type == "run.needs_human"

        asyncio.run(_verify_sse())
        events = reopened.list_events(since_id=0)
        assert len(events) == 1
        assert events[0].spec_id == "FIX-001"


def test_config_roundtrip_with_antigravity_runner_and_github_app(tmp_path: Path) -> None:
    cfg = ProjectConfig(
        project_name="live-repo",
        default_branch="master",
        runner=RunnerKind.ANTIGRAVITY,
        host=HostKind.GITHUB,
        github_app=GitHubAppConfig(
            app_id=100001,
            installation_id=200002,
            private_key_path="~/.config/forgecruise/bot.pem",
            bot_name="forgecruise-bot[bot]",
            bot_email="100001+forgecruise-bot[bot]@users.noreply.github.com",
        ),
    )
    save_config(tmp_path, cfg)
    reloaded = load_config(tmp_path)
    assert reloaded.runner == RunnerKind.ANTIGRAVITY
    assert reloaded.host == HostKind.GITHUB
    assert reloaded.github_app is not None
    assert reloaded.github_app.app_id == 100001
    assert reloaded.github_app.installation_id == 200002
    assert reloaded.github_app.resolved_private_key_path().name == "bot.pem"


def test_config_env_overrides_runner_host_and_model_without_mutating_yaml(
    tmp_path: Path,
) -> None:
    cfg = ProjectConfig(
        project_name="multi-device",
        default_branch="master",
        runner=RunnerKind.ANTIGRAVITY,
        host=HostKind.GITHUB,
    )
    save_config(tmp_path, cfg)

    overridden = load_config(
        tmp_path,
        env={
            ENV_RUNNER: "codex",
            ENV_HOST: "local",
            ENV_CODING_MODEL: "gemini-2.5-pro",
            ENV_CODING_EFFORT: "high",
            ENV_REVIEW_MODEL: "gpt-5",
            ENV_REVIEW_EFFORT: "medium",
            ENV_CONVERGE_MODEL: "claude-opus",
            ENV_CONVERGE_EFFORT: "max",
        },
    )
    assert overridden.runner == RunnerKind.CODEX
    assert overridden.host == HostKind.LOCAL
    assert overridden.coding_model == "gemini-2.5-pro"
    assert overridden.coding_effort == ReasoningEffort.HIGH
    assert overridden.review_model == "gpt-5"
    assert overridden.review_effort == ReasoningEffort.MEDIUM
    assert overridden.converge_model == "claude-opus"
    assert overridden.converge_effort == ReasoningEffort.MAX

    # Disk YAML remains untouched and can be loaded raw via apply_overrides=False
    raw = load_config(
        tmp_path,
        apply_overrides=False,
        env={ENV_RUNNER: "codex", ENV_HOST: "local"},
    )
    assert raw.runner == RunnerKind.ANTIGRAVITY
    assert raw.host == HostKind.GITHUB

    with pytest.raises(ConfigError, match=ENV_RUNNER):
        load_config(tmp_path, env={ENV_RUNNER: "unknown-runner"})

    with pytest.raises(ConfigError, match=ENV_HOST):
        load_config(tmp_path, env={ENV_HOST: "unknown-host"})

    # New multi-platform hosts & dual-loop env overrides
    multi_env = load_config(
        tmp_path,
        env={
            ENV_HOST: "gitlab",
            ENV_OWNER: "dennis",
            ENV_WORKER_ROLE: "dispatch",
            ENV_HOST_ID: "laptop-01",
            ENV_HANDOFF_MODE: "git_state",
        },
    )
    assert multi_env.host == HostKind.GITLAB
    assert multi_env.owner_filter == "dennis"
    assert multi_env.worker_role == WorkerRole.DISPATCH
    assert multi_env.host_id == "laptop-01"
    assert multi_env.resolved_host_id() == "laptop-01"
    assert multi_env.handoff_mode == HandoffMode.GIT_STATE

    bb_env = load_config(tmp_path, env={ENV_HOST: "bitbucket"})
    assert bb_env.host == HostKind.BITBUCKET

    with pytest.raises(ConfigError, match=ENV_WORKER_ROLE):
        load_config(tmp_path, env={ENV_WORKER_ROLE: "invalid-role"})

    with pytest.raises(ConfigError, match=ENV_HANDOFF_MODE):
        load_config(tmp_path, env={ENV_HANDOFF_MODE: "invalid-handoff"})


def test_github_app_key_source_status_precedence(tmp_path: Path) -> None:
    missing_file = tmp_path / "missing.pem"
    existing_file = tmp_path / "existing.pem"
    existing_file.write_text("placeholder", encoding="utf-8")

    app_cfg = GitHubAppConfig(
        app_id=100001,
        installation_id=200002,
        private_key_path=str(missing_file),
    )

    ok_missing, src_missing = app_cfg.key_source_status(env={})
    assert ok_missing is False
    assert src_missing == f"file:{missing_file}"

    ok_path, src_path = app_cfg.key_source_status(
        env={ENV_GITHUB_APP_PRIVATE_KEY_PATH: str(existing_file)}
    )
    assert ok_path is True
    assert src_path == f"env:{ENV_GITHUB_APP_PRIVATE_KEY_PATH}:{existing_file}"

    ok_b64, src_b64 = app_cfg.key_source_status(
        env={
            ENV_GITHUB_APP_PRIVATE_KEY_B64: "ZHVtbXk=",
            ENV_GITHUB_APP_PRIVATE_KEY_PATH: str(missing_file),
        }
    )
    assert ok_b64 is True
    assert src_b64 == f"env:{ENV_GITHUB_APP_PRIVATE_KEY_B64}"

    ok_raw, src_raw = app_cfg.key_source_status(
        env={
            ENV_GITHUB_APP_PRIVATE_KEY: "raw-key",
            ENV_GITHUB_APP_PRIVATE_KEY_B64: "ZHVtbXk=",
        }
    )
    assert ok_raw is True
    assert src_raw == f"env:{ENV_GITHUB_APP_PRIVATE_KEY}"


def test_spec_ownership_scoped_ids_render_omission_and_sha_determinism(temp_repo: Path) -> None:
    # 1. SPEC_ID_PATTERN accepts both sequential and team-scoped IDs
    for valid_id in ("FEAT-001", "FIX-042", "FEAT-DS-001", "FEAT-2612-001", "PERF-ALICE-1234"):
        assert SPEC_ID_PATTERN.match(valid_id), f"Expected {valid_id} to match"
    for invalid_id in ("FEAT-1", "FEAT-X-001", "FEAT-TOOLONGSCOPE-001", "feat-001", "123-001"):
        assert SPEC_ID_PATTERN.match(invalid_id) is None, f"Expected {invalid_id} to fail"

    # 2. Legacy spec without owner/reviewers/dispatch_mode parses with defaults & clean render
    legacy_raw = """---
id: FEAT-001
title: Legacy spec without routing fields
kind: feat
status: draft
target_branch: main
depends_on: []
allowed_paths:
  - app/
authorized_protected_paths: []
verify_cmd: null
---

## Goal
Keep backward compatibility.
"""
    legacy_spec = parse_spec_markdown(legacy_raw, slug="legacy")
    assert legacy_spec.owner is None
    assert legacy_spec.reviewers == []
    assert legacy_spec.dispatch_mode == DispatchMode.ANY

    rendered_legacy = render_spec_markdown(legacy_spec)
    assert "owner:" not in rendered_legacy
    assert "reviewers:" not in rendered_legacy
    assert "dispatch_mode:" not in rendered_legacy

    # 3. compute_spec_sha is deterministic across CRLF, file_path, slug, archived, and re-export
    assert compute_spec_sha is specs_compute_spec_sha
    sha_a = compute_spec_sha(legacy_spec)
    assert len(sha_a) == 64
    moved_copy = legacy_spec.model_copy(
        update={
            "slug": "different-slug",
            "file_path": "specs/archive/FEAT-001-legacy/spec.md",
            "archived": True,
            "body_markdown": legacy_spec.body_markdown.replace("\n", "\r\n") + "\n\n",
        }
    )
    assert compute_spec_sha(moved_copy) == sha_a

    # Explicit defaults hash identically to omitted legacy fields, while real changes alter SHA
    explicit_defaults = legacy_spec.model_copy(
        update={"owner": None, "reviewers": [], "dispatch_mode": DispatchMode.ANY}
    )
    assert compute_spec_sha(explicit_defaults) == sha_a

    owned_copy = legacy_spec.model_copy(update={"owner": "dennis"})
    assert compute_spec_sha(owned_copy) != sha_a

    # 4. Scoped ID generation & explicit ownership fields in FilesystemSpecStore
    cfg = load_config(temp_repo)
    store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)

    s1 = store.create_spec(
        kind=SpecKind.FEAT,
        slug="first-scoped",
        title="First scoped feature",
        spec_id_strategy=SpecIdStrategy.SCOPED,
        owner="Dennis Smith",
        reviewers=["alice", "bob", "Alice"],
        dispatch_mode=DispatchMode.LOCAL,
    )
    assert s1.id == "FEAT-DS-001"
    assert s1.owner == "Dennis Smith"
    assert s1.reviewers == ["alice", "bob"]
    assert s1.dispatch_mode == DispatchMode.LOCAL

    s1_raw = store.resolve_spec_path(s1).read_text(encoding="utf-8")
    assert "owner: Dennis Smith" in s1_raw
    assert "dispatch_mode: local" in s1_raw
    assert "- alice" in s1_raw

    s2 = store.create_spec(
        kind=SpecKind.FEAT,
        slug="second-scoped",
        spec_id_strategy="scoped",
        owner="Dennis Smith",
    )
    assert s2.id == "FEAT-DS-002"

    # Without owner (or with non-ASCII / out-of-range owner), scoped strategy fails closed
    for bad_owner in (None, "", "   ", "张三", "Dennis 张", "a", "christopher"):
        with pytest.raises(SpecValidationError) as exc_info:
            store.create_spec(
                kind=SpecKind.FIX,
                slug="fail-closed-scoped",
                spec_id_strategy=SpecIdStrategy.SCOPED,
                owner=bad_owner,
            )
        msg = str(exc_info.value)
        assert "--scope <TOKEN>" in msg
        assert "FORGECRUISE_SPEC_SCOPE" in msg
        assert ".forgecruise/local.yaml" in msg
        assert "spec_id_scope" in msg

    # Explicit spec_scope overrides missing or Chinese owner cleanly
    s_scoped = store.create_spec(
        kind=SpecKind.FIX,
        slug="explicit-scope",
        spec_id_strategy=SpecIdStrategy.SCOPED,
        spec_scope="zh1",
        owner="张三",
    )
    assert s_scoped.id == "FIX-ZH1-001"

    # Explicit scoped ID and invalid ID validation
    s_explicit = store.create_spec(
        kind=SpecKind.PERF,
        slug="explicit-scoped",
        spec_id="PERF-2612-007",
        owner="alice",
        dispatch_mode="shared",
    )
    assert s_explicit.id == "PERF-2612-007"
    assert s_explicit.dispatch_mode == DispatchMode.SHARED

    with pytest.raises(SpecValidationError, match="spec_id"):
        store.create_spec(
            kind=SpecKind.FIX,
            slug="both-id-and-scope",
            spec_id="FIX-DS-009",
            spec_scope="DS",
        )

    with pytest.raises(SpecValidationError, match="Spec ID"):
        store.create_spec(kind=SpecKind.FIX, slug="bad-id", spec_id="INVALID")


def test_host_auth_and_dual_loop_config_roundtrip_and_local_overrides(tmp_path: Path) -> None:
    cfg = ProjectConfig(
        project_name="team-repo",
        host=HostKind.BITBUCKET,
        worker_role=WorkerRole.DISPATCH,
        handoff_mode=HandoffMode.GIT_STATE,
        handoff_branch="fc/team-state",
        pr_creation_mode=PrCreationMode.SHARED_BOT,
        default_dispatch_mode=DispatchMode.LOCAL,
        spec_id_strategy=SpecIdStrategy.SCOPED,
        max_dispatch_autofix_rounds=1,
        dispatch_verify_cmd="pytest tests/unit -q",
        converge_verify_cmd="pytest -q",
        converge_runner=RunnerKind.CODEX,
        converge_model="gemini-2.5-pro",
        host_auth=HostAuthConfig(
            provider="bitbucket",
            flavor="server",
            api_base_url="https://bitbucket.internal/rest/api/1.0",
            project_key="ENG",
            repo_slug="team-repo",
            bot_name="fc-bot",
            bot_email="fc-bot@example.com",
            token_env="BITBUCKET_BOT_TOKEN",
            token_file="~/.config/forgecruise/bb.token",
            human_token_env="BITBUCKET_HUMAN_TOKEN",
        ),
    )
    save_config(tmp_path, cfg)
    reloaded = load_config(tmp_path, env={})
    assert reloaded.host == HostKind.BITBUCKET
    assert reloaded.worker_role == WorkerRole.DISPATCH
    assert reloaded.handoff_mode == HandoffMode.GIT_STATE
    assert reloaded.handoff_branch == "fc/team-state"
    assert reloaded.pr_creation_mode == PrCreationMode.SHARED_BOT
    assert reloaded.default_dispatch_mode == DispatchMode.LOCAL
    assert reloaded.spec_id_strategy == SpecIdStrategy.SCOPED
    assert reloaded.max_dispatch_autofix_rounds == 1
    assert reloaded.dispatch_verify_cmd == "pytest tests/unit -q"
    assert reloaded.converge_verify_cmd == "pytest -q"
    assert reloaded.converge_runner == RunnerKind.CODEX
    assert reloaded.converge_model == "gemini-2.5-pro"
    assert reloaded.resolved_host_id()  # falls back to non-empty hostname
    assert reloaded.host_auth is not None
    assert reloaded.host_auth.provider == "bitbucket"
    assert reloaded.host_auth.flavor == "server"
    assert reloaded.host_auth.project_key == "ENG"
    assert reloaded.host_auth.repo_slug == "team-repo"
    assert reloaded.host_auth.resolved_token_file() is not None
    assert reloaded.host_auth.resolved_token_file().name == "bb.token"

    # Machine-local `.forgecruise/local.yaml` overrides single-repo config without mutating YAML
    local_overrides_path(tmp_path).write_text(
        yaml.safe_dump(
            {
                "worker_role": "converge",
                "owner_filter": "alice",
                "host_id": "shared-host-01",
            }
        ),
        encoding="utf-8",
    )
    with_local = load_config(tmp_path, env={})
    assert with_local.worker_role == WorkerRole.CONVERGE
    assert with_local.owner_filter == "alice"
    assert with_local.host_id == "shared-host-01"

    # Env overrides beat local.yaml
    with_env = load_config(
        tmp_path,
        env={ENV_WORKER_ROLE: "all", ENV_OWNER: "bob", ENV_HOST_ID: "env-host"},
    )
    assert with_env.worker_role == WorkerRole.ALL
    assert with_env.owner_filter == "bob"
    assert with_env.host_id == "env-host"

    # apply_overrides=False ignores local.yaml and env
    raw = load_config(tmp_path, apply_overrides=False, env={ENV_OWNER: "bob"})
    assert raw.worker_role == WorkerRole.DISPATCH
    assert raw.owner_filter is None


def test_sqlite_legacy_specs_index_migration(tmp_path: Path) -> None:
    """Opening a pre-FEAT-002 SQLite DB migrates `specs_index` without data loss."""
    db_file = tmp_path / "legacy-runtime.db"
    conn = sqlite3.connect(str(db_file))
    with conn:
        conn.executescript(
            """
            CREATE TABLE specs_index (
                id TEXT PRIMARY KEY,
                slug TEXT NOT NULL,
                title TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                target_branch TEXT NOT NULL,
                spec_review INTEGER NOT NULL,
                spec_approved INTEGER NOT NULL,
                depends_on_json TEXT NOT NULL,
                allowed_paths_json TEXT NOT NULL,
                authorized_protected_paths_json TEXT NOT NULL,
                verify_cmd TEXT,
                file_path TEXT NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0,
                body_markdown TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO specs_index (
                id, slug, title, kind, status, target_branch,
                spec_review, spec_approved, depends_on_json,
                allowed_paths_json, authorized_protected_paths_json,
                verify_cmd, file_path, archived, body_markdown, updated_at
            ) VALUES (
                'FIX-001', 'legacy-row', 'Legacy Row', 'fix', 'ready', 'main',
                0, 0, '[]', '["app/"]', '[]', NULL,
                'specs/active/FIX-001-legacy-row/spec.md', 0,
                '## Goal\nLegacy\n', '2026-12-01T00:00:00Z'
            );
            """
        )
    conn.close()

    with RuntimeStore(db_file) as store:
        legacy = store.get_indexed_spec("FIX-001")
        assert legacy is not None
        assert legacy.owner is None
        assert legacy.reviewers == []
        assert legacy.dispatch_mode == DispatchMode.ANY

        updated = legacy.model_copy(
            update={
                "owner": "dennis",
                "reviewers": ["alice"],
                "dispatch_mode": DispatchMode.LOCAL,
            }
        )
        store.upsert_spec(updated)
        reloaded = store.get_indexed_spec("FIX-001")
        assert reloaded is not None
        assert reloaded.owner == "dennis"
        assert reloaded.reviewers == ["alice"]
        assert reloaded.dispatch_mode == DispatchMode.LOCAL
        assert reloaded.base_branch is None
        assert reloaded.promote_from is None
        assert reloaded.wait_for_branch_specs is True
        assert reloaded.merge_strategy is None
        assert reloaded.integration_review is True
        assert reloaded.base_sync_strategy == BaseSyncStrategy.TRIAL_MERGE

        promoted = reloaded.model_copy(
            update={
                "promote_from": "feat/billing",
                "wait_for_branch_specs": False,
                "merge_strategy": MergeStrategy.REBASE,
                "integration_review": False,
                "base_sync_strategy": BaseSyncStrategy.MERGE_BASE,
            }
        )
        store.upsert_spec(promoted)
        reloaded_promo = store.get_indexed_spec("FIX-001")
        assert reloaded_promo is not None
        assert reloaded_promo.is_promotion is True
        assert reloaded_promo.promote_from == "feat/billing"
        assert reloaded_promo.wait_for_branch_specs is False
        assert reloaded_promo.merge_strategy == MergeStrategy.REBASE
        assert reloaded_promo.integration_review is False
        assert reloaded_promo.base_sync_strategy == BaseSyncStrategy.MERGE_BASE


def test_promotion_frontmatter_invariants_clean_yaml_and_config_defaults(
    temp_repo: Path, tmp_path: Path
) -> None:
    # 1. Config defaults and multi-project workspace inheritance
    cfg = ProjectConfig()
    assert cfg.default_merge_strategy == MergeStrategy.SQUASH
    assert cfg.default_promotion_merge_strategy == MergeStrategy.MERGE
    assert cfg.promotion_autofix is True
    assert cfg.require_checks_on_unprotected is False

    ws_root = tmp_path / "ws"
    ws_cfg = WorkspaceConfig(
        default_merge_strategy=MergeStrategy.REBASE,
        default_promotion_merge_strategy=MergeStrategy.MERGE,
        promotion_autofix=False,
        require_checks_on_unprotected=True,
    )
    save_workspace_config(ws_root, ws_cfg)
    proj_dir = project_dir_path(ws_root, ws_cfg, "demo")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump({"project_name": "demo", "repo_path": str(temp_repo)}),
        encoding="utf-8",
    )
    ctx = load_workspace_project_context(ws_root, "demo", apply_overrides=False)
    assert ctx.config.default_merge_strategy == MergeStrategy.REBASE
    assert ctx.config.default_promotion_merge_strategy == MergeStrategy.MERGE
    assert ctx.config.promotion_autofix is False
    assert ctx.config.require_checks_on_unprotected is True

    # 2. Frontmatter invariants on promote_from / base_branch / spec_review
    promo_raw = """---
id: PROMOTE-001
title: Promote billing integration branch
kind: feat
status: draft
target_branch: main
promote_from: feat/billing
---

## Goal
Promote feat/billing to main.
"""
    promo = parse_spec_markdown(promo_raw, slug="promote-billing")
    assert promo.is_promotion is True
    assert promo.spec_review is False  # defaults to False even when kind=feat
    assert promo.wait_for_branch_specs is True
    assert promo.integration_review is True
    assert promo.base_sync_strategy == BaseSyncStrategy.TRIAL_MERGE

    explicit_review_promo = parse_spec_markdown(
        promo_raw.replace(
            "promote_from: feat/billing", "promote_from: feat/billing\nspec_review: true"
        )
    )
    assert explicit_review_promo.spec_review is True

    with pytest.raises(SpecValidationError, match="promote_from"):
        parse_spec_markdown(promo_raw.replace("promote_from: feat/billing", "promote_from: main"))

    with pytest.raises(SpecValidationError, match="base_branch"):
        parse_spec_markdown(
            promo_raw.replace(
                "promote_from: feat/billing", "promote_from: feat/billing\nbase_branch: main"
            )
        )

    with pytest.raises(SpecValidationError, match="base_branch"):
        parse_spec_markdown(
            """---
id: FIX-010
title: Invalid self base
kind: fix
target_branch: feat/x
base_branch: feat/x
---

## Goal
Invalid.
"""
        )

    # 3. Legacy specs omit all 6 new fields when at defaults
    spec_store = FilesystemSpecStore(
        specs_root_path(temp_repo, load_config(temp_repo)), repo_root=temp_repo
    )
    legacy = spec_store.create_spec(kind=SpecKind.FIX, slug="plain-fix", title="Plain fix")
    rendered_legacy = render_spec_markdown(legacy)
    for key in (
        "base_branch:",
        "promote_from:",
        "wait_for_branch_specs:",
        "merge_strategy:",
        "integration_review:",
        "base_sync_strategy:",
    ):
        assert key not in rendered_legacy

    # 4. Auto-allocates PROMOTE-NNN and round-trips non-default promotion fields
    auto_promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="ship-billing",
        title="Promote billing to main",
        target_branch="main",
        promote_from="feat/billing",
        wait_for_branch_specs=False,
        merge_strategy=MergeStrategy.REBASE,
        integration_review=False,
        base_sync_strategy=BaseSyncStrategy.MERGE_BASE,
    )
    assert auto_promo.id == "PROMOTE-001"
    assert auto_promo.spec_review is False
    rendered_promo = render_spec_markdown(auto_promo)
    assert "promote_from: feat/billing" in rendered_promo
    assert "wait_for_branch_specs: false" in rendered_promo
    assert "merge_strategy: rebase" in rendered_promo
    assert "integration_review: false" in rendered_promo
    assert "base_sync_strategy: merge_base" in rendered_promo
    reparsed = parse_spec_markdown(rendered_promo, slug="ship-billing")
    assert reparsed.merge_strategy == MergeStrategy.REBASE
    assert reparsed.base_sync_strategy == BaseSyncStrategy.MERGE_BASE


def test_branch_lineage_dag_validation_rules(temp_repo: Path) -> None:
    spec_store = FilesystemSpecStore(
        specs_root_path(temp_repo, load_config(temp_repo)), repo_root=temp_repo
    )

    main_base = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="main-foundation",
        target_branch="main",
    )
    sub_a = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="sub-a",
        target_branch="feat/billing",
        base_branch="main",
        depends_on=[main_base.id],  # valid: T_A == parent_of(T_B)
    )
    sub_b = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="sub-b",
        target_branch="feat/billing",
        depends_on=[sub_a.id],  # valid: T_A == T_B
    )
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-billing",
        target_branch="main",
        promote_from="feat/billing",
        depends_on=[sub_b.id],  # valid: B.is_promotion and B.promote_from == T_A
    )
    assert spec_store.validate_dependency_graph() == []

    # Reject cross-branch dependency mismatch (sibling branch feat/other -> feat/billing)
    bad_sibling = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="other-branch",
        target_branch="feat/other",
        base_branch="main",
        depends_on=[sub_a.id],
    )
    errors = spec_store.validate_dependency_graph()
    assert any(
        bad_sibling.id in err and sub_a.id in err and "incompatible branch lineage" in err
        for err in errors
    )
    # Close invalid sibling so graph is clean again
    spec_store.set_status(bad_sibling.id, SpecStatus.CLOSED)
    assert spec_store.validate_dependency_graph() == []

    # Reject conflicting base_branch for same target_branch
    conflict_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="conflicting-base",
        target_branch="feat/billing",
        base_branch="develop",
    )
    errors = spec_store.validate_dependency_graph()
    assert any("Conflicting base_branch" in err and "feat/billing" in err for err in errors)
    spec_store.set_status(conflict_spec.id, SpecStatus.CLOSED)
    assert spec_store.validate_dependency_graph() == []

    # Reject duplicate active Promotion Specs for same (promote_from, target_branch)
    dup_promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-billing-dup",
        target_branch="main",
        promote_from="feat/billing",
    )
    assert dup_promo.id == "PROMOTE-002"
    errors = spec_store.validate_dependency_graph()
    assert any(
        "Duplicate active Promotion Specs" in err and promo.id in err and dup_promo.id in err
        for err in errors
    )

    # Archiving/merging the first Promotion Spec allows the second to be the sole active one
    spec_store.archive_spec(promo.id)
    assert spec_store.validate_dependency_graph() == []


def test_retarget_specs_validation_and_atomic_rollback(temp_repo: Path) -> None:
    spec_store = FilesystemSpecStore(
        specs_root_path(temp_repo, load_config(temp_repo)), repo_root=temp_repo
    )

    s1 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="collab-base",
        target_branch="main",
        allowed_paths=["app/"],
    )
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="collab-child",
        target_branch="main",
        depends_on=[s1.id],
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s1.id)  # review_required
    spec_store.mark_ready(s2.id)  # ready

    # 1. Partial retarget breaks dependency lineage (s2 on main cannot depend on s1 on feat/collab)
    with pytest.raises(SpecValidationError, match="incompatible branch lineage"):
        spec_store.retarget_specs([s1.id], target_branch="feat/collab", base_branch="main")
    # Zero partial writes on disk
    assert spec_store.get_spec(s1.id).target_branch == "main"
    assert spec_store.get_spec(s1.id).base_branch is None

    # 2. Retargeting both together succeeds atomically
    retargeted = spec_store.retarget_specs(
        [s1.id, s2.id],
        target_branch="feat/collab",
        base_branch="main",
    )
    assert [s.id for s in retargeted] == [s1.id, s2.id]
    assert spec_store.get_spec(s1.id).target_branch == "feat/collab"
    assert spec_store.get_spec(s1.id).base_branch == "main"
    assert spec_store.get_spec(s2.id).target_branch == "feat/collab"
    assert spec_store.get_spec(s2.id).base_branch == "main"
    assert spec_store.validate_dependency_graph() == []

    # 3. Retargeting back to main clears matching base_branch automatically
    back = spec_store.retarget_specs([s1.id, s2.id], target_branch="main")
    assert all(s.target_branch == "main" and s.base_branch is None for s in back)

    # 4. Reject active, merged, closed, unknown, or Promotion specs without partial writes
    s_active = spec_store.create_spec(kind=SpecKind.FIX, slug="active-spec", target_branch="main")
    spec_store.set_status(s_active.id, SpecStatus.ACTIVE)

    s_closed = spec_store.create_spec(kind=SpecKind.FIX, slug="closed-spec", target_branch="main")
    spec_store.set_status(s_closed.id, SpecStatus.CLOSED)

    s_merged = spec_store.create_spec(kind=SpecKind.FIX, slug="merged-spec", target_branch="main")
    spec_store.archive_spec(s_merged.id)

    promo = spec_store.create_promotion_spec(
        promote_from="feat/collab",
        target_branch="main",
    )

    with pytest.raises(SpecNotFoundError):
        spec_store.retarget_specs([s1.id, "FIX-999"], target_branch="feat/collab")
    assert spec_store.get_spec(s1.id).target_branch == "main"

    for bad_spec in (s_active, s_closed, s_merged, promo):
        with pytest.raises(SpecValidationError):
            spec_store.retarget_specs([s1.id, bad_spec.id], target_branch="feat/collab")
        assert spec_store.get_spec(s1.id).target_branch == "main"

    # 5. Conflicting base_branch against another spec on the same target_branch is rejected
    s_other = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="existing-collab",
        target_branch="feat/collab",
        base_branch="main",
    )
    assert s_other.base_branch == "main"
    with pytest.raises(SpecValidationError, match="Conflicting base_branch"):
        spec_store.retarget_specs(
            [s1.id, s2.id], target_branch="feat/collab", base_branch="develop"
        )
    assert spec_store.get_spec(s1.id).target_branch == "main"
    assert spec_store.get_spec(s2.id).target_branch == "main"


def test_create_promotion_spec_auto_discovery_and_rollback(temp_repo: Path) -> None:
    spec_store = FilesystemSpecStore(
        specs_root_path(temp_repo, load_config(temp_repo)), repo_root=temp_repo
    )

    m1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="branch-part-1",
        target_branch="feat/multi-mode",
        base_branch="main",
    )
    m2 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="branch-part-2",
        target_branch="feat/multi-mode",
        depends_on=[m1.id],
    )
    m_closed = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="branch-closed",
        target_branch="feat/multi-mode",
    )
    spec_store.set_status(m_closed.id, SpecStatus.CLOSED)
    _unrelated = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="unrelated-main",
        target_branch="main",
    )

    promo = spec_store.create_promotion_spec(
        promote_from="feat/multi-mode",
        target_branch="main",
        merge_strategy=MergeStrategy.MERGE,
        base_sync_strategy=BaseSyncStrategy.MERGE_BASE,
        verify_cmd="pytest -q",
        owner="dennis",
    )
    assert promo.id == "PROMOTE-001"
    assert promo.is_promotion is True
    assert promo.promote_from == "feat/multi-mode"
    assert promo.target_branch == "main"
    assert promo.depends_on == sorted([m1.id, m2.id])
    assert promo.merge_strategy == MergeStrategy.MERGE
    assert promo.base_sync_strategy == BaseSyncStrategy.MERGE_BASE
    assert promo.verify_cmd == "pytest -q"
    assert promo.owner == "dennis"
    assert promo.spec_review is False
    assert spec_store.validate_dependency_graph() == []

    # Duplicate active Promotion Spec for same branch pair is rejected and rolled back cleanly
    with pytest.raises(SpecValidationError, match="Duplicate active Promotion Specs"):
        spec_store.create_promotion_spec(
            promote_from="feat/multi-mode",
            target_branch="main",
        )
    all_ids = [item.id for item in spec_store.list_specs(include_archived=True)]
    assert "PROMOTE-002" not in all_ids

    # Explicit depends_on and explicit spec_id are respected
    other_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="other-branch-task",
        target_branch="feat/other",
        base_branch="main",
    )
    explicit_promo = spec_store.create_promotion_spec(
        promote_from="feat/other",
        target_branch="main",
        spec_id="PROMOTE-099",
        depends_on=[other_spec.id],
        integration_review=False,
        wait_for_branch_specs=False,
        spec_review=True,
    )
    assert explicit_promo.id == "PROMOTE-099"
    assert explicit_promo.depends_on == [other_spec.id]
    assert explicit_promo.integration_review is False
    assert explicit_promo.wait_for_branch_specs is False
    assert explicit_promo.spec_review is True


def test_review_policy_config_layers_and_review_request_isolation(
    temp_repo: Path, tmp_path: Path
) -> None:
    # Default policy values & backward-compatible deprecated knob handling
    default_policy = ReviewPolicyConfig()
    assert default_policy.scope_policy == ReviewScopePolicy.FROZEN_DELTA
    assert default_policy.skeptic_verifier_mode == "auto"
    assert default_policy.enforce_monotonic_convergence is True
    assert default_policy.max_stagnant_rounds == 1

    # ReviewRequest strictly forbids lessons and session_ref (epistemic isolation)
    assert "lessons" not in ReviewRequest.model_fields
    assert "session_ref" not in ReviewRequest.model_fields
    assert ReviewMode.DISCOVERY.value == "discovery"
    assert ReviewMode.SKEPTIC_VERIFY.value == "skeptic_verify"

    # Multi-layer inheritance: workspace.yaml -> project config.yaml -> local.yaml
    ws_root = tmp_path / "ws-review"
    ws_cfg = WorkspaceConfig(
        review_policy=ReviewPolicyConfig(
            scope_policy=ReviewScopePolicy.FULL,
            skeptic_verifier_mode="blocking_only",
            skeptic_verifier_model="gemini-pro",
        )
    )
    save_workspace_config(ws_root, ws_cfg)
    proj_dir = project_dir_path(ws_root, ws_cfg, "demo")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "demo",
                "repo_path": str(temp_repo),
                "review_policy": {"scope_policy": "frozen_delta"},
            }
        ),
        encoding="utf-8",
    )

    ctx_no_local = load_workspace_project_context(ws_root, "demo", apply_overrides=False)
    assert ctx_no_local.config.review_policy.scope_policy == ReviewScopePolicy.FROZEN_DELTA
    assert ctx_no_local.config.review_policy.skeptic_verifier_mode == "blocking_only"
    assert ctx_no_local.config.review_policy.skeptic_verifier_model == "gemini-pro"

    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "review_policy": {"skeptic_verifier_mode": "off"},
                "projects": {
                    "demo": {"review_policy": {"skeptic_verifier_model": "gpt-5"}},
                },
            }
        ),
        encoding="utf-8",
    )
    ctx_with_local = load_workspace_project_context(ws_root, "demo", apply_overrides=True)
    assert ctx_with_local.config.review_policy.scope_policy == ReviewScopePolicy.FROZEN_DELTA
    assert ctx_with_local.config.review_policy.skeptic_verifier_mode == "off"
    assert ctx_with_local.config.review_policy.skeptic_verifier_model == "gpt-5"


def test_review_policy_sharding_skeptic_defaults_validation_and_cli_wiring(
    temp_repo: Path, tmp_path: Path
) -> None:
    import warnings

    from forgecruise.config import resolve_workspace
    from forgecruise.factory import build_engine
    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.models import FindingVerificationVerdict, ReviewResult
    from forgecruise.runners.antigravity import AntigravityRunner
    from forgecruise.runners.codex import CodexRunner

    default_policy = ReviewPolicyConfig()
    assert default_policy.skeptic_verifier_mode == "auto"
    assert default_policy.skeptic_verifier_runner is None
    assert default_policy.skeptic_verifier_model is None
    assert default_policy.skeptic_verifier_effort is None

    # Deprecated sharding / Tier-1 coverage keys are tolerated with DeprecationWarning
    legacy_payload = {
        "max_inline_diff_bytes": 128 * 1024,
        "shard_large_diffs": True,
        "shard_diff_threshold_bytes": 96 * 1024,
        "max_review_shards": 8,
        "max_parallel_shards": 3,
        "max_coverage_recovery_shards": 6,
        "fail_closed_on_tier1_truncation": True,
        "skeptic_verifier_mode": "blocking_only",
    }
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        loaded_legacy = ReviewPolicyConfig.model_validate(legacy_payload)
    assert loaded_legacy.skeptic_verifier_mode == "blocking_only"
    assert any(
        issubclass(w.category, DeprecationWarning) and "max_inline_diff_bytes" in str(w.message)
        for w in caught
    )

    # Deprecated keys also load cleanly from config.yaml and local.yaml without crashing
    cfg_path = temp_repo / ".forgecruise" / "config.yaml"
    raw_cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    raw_cfg["review_policy"] = {
        "max_inline_diff_bytes": 65536,
        "fail_closed_on_tier1_truncation": False,
        "max_stagnant_rounds": 2,
    }
    cfg_path.write_text(yaml.safe_dump(raw_cfg, sort_keys=False), encoding="utf-8")
    local_path = temp_repo / ".forgecruise" / "local.yaml"
    local_path.write_text(
        yaml.safe_dump(
            {
                "review_policy": {
                    "shard_large_diffs": False,
                    "max_review_shards": 4,
                    "max_parallel_shards": 2,
                    "max_coverage_recovery_shards": 3,
                    "shard_diff_threshold_bytes": 32768,
                    "skeptic_verifier_mode": "off",
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    try:
        with warnings.catch_warnings(record=True) as yaml_warnings:
            warnings.simplefilter("always")
            loaded_cfg = load_config(temp_repo, apply_overrides=True)
        assert loaded_cfg.review_policy.skeptic_verifier_mode == "off"
        assert any(
            issubclass(w.category, DeprecationWarning) and "max_stagnant_rounds" in str(w.message)
            for w in yaml_warnings
        )
    finally:
        local_path.unlink(missing_ok=True)

    # Model shapes
    verdict = FindingVerificationVerdict(
        finding_id="run-001-r0-f1",
        confirmed=False,
        adjusted_severity=FindingSeverity.MINOR,
        rationale="Already guarded.",
    )
    res = ReviewResult(summary="ok", verdicts=[verdict])
    assert res.verdicts[0].finding_id == "run-001-r0-f1"

    # CLI _build_engine wires dedicated skeptic_verifier_runner from review_policy
    cfg = load_config(temp_repo).model_copy(
        update={
            "runner": RunnerKind.MOCK,
            "review_policy": ReviewPolicyConfig(
                skeptic_verifier_runner=RunnerKind.CODEX,
                skeptic_verifier_mode="blocking_only",
            ),
        }
    )
    save_config(temp_repo, cfg)
    ctx = resolve_workspace(temp_repo, explicit_path=True)
    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    with RuntimeStore(ctx.runtime_db) as store:
        engine = build_engine(ctx, spec_store, lesson_store, store)
        assert isinstance(engine.skeptic_verifier_runner, CodexRunner)
        assert isinstance(engine.review_orchestrator.skeptic_verifier_runner, CodexRunner)

    # Antigravity skeptic_verifier_model override
    cfg_agy = cfg.model_copy(
        update={
            "review_policy": ReviewPolicyConfig(
                skeptic_verifier_runner=RunnerKind.ANTIGRAVITY,
                skeptic_verifier_model="Gemini Neon (Medium)",
            )
        }
    )
    save_config(temp_repo, cfg_agy)
    ctx_agy = resolve_workspace(temp_repo, explicit_path=True)
    with RuntimeStore(ctx_agy.runtime_db) as store:
        engine_agy = build_engine(ctx_agy, spec_store, lesson_store, store)
        assert isinstance(engine_agy.skeptic_verifier_runner, AntigravityRunner)
        assert engine_agy.skeptic_verifier_runner.model == "Gemini Neon (Medium)"

    # Multi-project layered merge preserves skeptic fields and tolerates deprecated keys
    ws_root = tmp_path / "ws-skeptic"
    ws_cfg = WorkspaceConfig(
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="blocking_only",
            skeptic_verifier_runner=RunnerKind.CODEX,
        )
    )
    save_workspace_config(ws_root, ws_cfg)
    proj_dir = project_dir_path(ws_root, ws_cfg, "demo")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "demo",
                "repo_path": str(temp_repo),
                "review_policy": {
                    "final_audit_max_subcalls": 6,
                    "max_stagnant_rounds": 3,
                    "max_parallel_shards": 4,
                },
            }
        ),
        encoding="utf-8",
    )
    with warnings.catch_warnings(record=True) as ws_warnings:
        warnings.simplefilter("always")
        merged_ctx = load_workspace_project_context(ws_root, "demo", apply_overrides=False)
    assert merged_ctx.config.review_policy.skeptic_verifier_mode == "blocking_only"
    assert merged_ctx.config.review_policy.skeptic_verifier_runner == RunnerKind.CODEX
    assert any(issubclass(w.category, DeprecationWarning) for w in ws_warnings)


def test_sqlite_legacy_review_findings_migration_preserves_rows_and_new_fields(
    tmp_path: Path,
) -> None:
    """Opening a pre-FEAT-013 runtime.db migrates `review_findings` without data loss."""
    db_file = tmp_path / "legacy-findings.db"
    conn = sqlite3.connect(str(db_file))
    with conn:
        conn.executescript(
            """
            CREATE TABLE runs (
                id TEXT PRIMARY KEY,
                spec_id TEXT NOT NULL,
                phase TEXT NOT NULL,
                branch_name TEXT NOT NULL,
                target_branch TEXT NOT NULL,
                worktree_path TEXT,
                base_sha TEXT,
                head_sha TEXT,
                autofix_round INTEGER NOT NULL DEFAULT 0,
                max_autofix_rounds INTEGER NOT NULL DEFAULT 2,
                pr_number INTEGER,
                pr_url TEXT,
                pr_approved INTEGER NOT NULL DEFAULT 0,
                merge_sha TEXT,
                needs_human_gate TEXT,
                status_reason TEXT NOT NULL DEFAULT '',
                suggested_cli TEXT,
                lessons_used_json TEXT NOT NULL DEFAULT '[]',
                changed_files_json TEXT NOT NULL DEFAULT '[]',
                coding_ms INTEGER NOT NULL DEFAULT 0,
                review_ms INTEGER NOT NULL DEFAULT 0,
                autofix_ms INTEGER NOT NULL DEFAULT 0,
                verify_ms INTEGER NOT NULL DEFAULT 0,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT
            );
            CREATE TABLE review_findings (
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                round_num INTEGER NOT NULL,
                severity TEXT NOT NULL,
                category TEXT NOT NULL,
                file_path TEXT,
                line INTEGER,
                title TEXT NOT NULL,
                detail TEXT NOT NULL
            );
            INSERT INTO runs (
                id, spec_id, phase, branch_name, target_branch, started_at, updated_at
            ) VALUES (
                'run-001', 'FIX-001', 'in_review', 'fc/FIX-001-legacy', 'main',
                '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
            );
            INSERT INTO review_findings (
                id, run_id, round_num, severity, category, file_path, line, title, detail
            ) VALUES (
                'run-001-r0-f1', 'run-001', 0, 'major', 'correctness',
                'app/service.py', 12, 'Legacy finding', 'Pre-migration detail'
            );
            """
        )
    conn.close()

    with RuntimeStore(db_file) as store:
        legacy_rows = store.list_findings("run-001")
        assert len(legacy_rows) == 1
        assert legacy_rows[0].title == "Legacy finding"
        assert legacy_rows[0].evidence_trace == ""
        assert legacy_rows[0].spec_clause is None
        assert legacy_rows[0].origin_finding_id is None
        assert legacy_rows[0].original_severity is None
        assert legacy_rows[0].disposition == FindingDisposition.ACTIVE
        assert legacy_rows[0].disposition_reason == ""

        enriched = ReviewFinding(
            id="run-001-r1-f1",
            run_id="run-001",
            round_num=1,
            severity=FindingSeverity.MINOR,
            category="correctness",
            file_path="app/untouched.py",
            line=9,
            title="Out-of-scope note",
            detail="Downgraded by control plane.",
            evidence_trace="app/untouched.py:9 -> branch -> note",
            spec_clause="Goal #1",
            origin_finding_id="run-001-r0-f1",
            original_severity=FindingSeverity.MAJOR,
            disposition=FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
            disposition_reason="Untouched file in delta verify.",
        )
        store.add_findings([enriched])

    with RuntimeStore(db_file) as reopened:
        all_rows = reopened.list_findings("run-001")
        assert len(all_rows) == 2
        saved = all_rows[1]
        assert saved.evidence_trace == "app/untouched.py:9 -> branch -> note"
        assert saved.spec_clause == "Goal #1"
        assert saved.origin_finding_id == "run-001-r0-f1"
        assert saved.original_severity == FindingSeverity.MAJOR
        assert saved.disposition == FindingDisposition.DOWNGRADED_OUT_OF_SCOPE
        assert saved.disposition_reason == "Untouched file in delta verify."


def test_timeout_and_continuation_config_defaults_bounds_and_layer_precedence(
    temp_repo: Path, tmp_path: Path
) -> None:
    # 1. Defaults on ProjectConfig and WorkspaceConfig
    default_proj = ProjectConfig()
    assert default_proj.coding_timeout_sec == 14400
    assert default_proj.review_timeout_sec == 7200
    assert default_proj.agent_idle_timeout_sec == 1200
    assert default_proj.verify_idle_timeout_sec == 1800
    assert default_proj.max_coding_continuations == 2

    default_ws = WorkspaceConfig()
    assert default_ws.coding_timeout_sec == 14400
    assert default_ws.review_timeout_sec == 7200
    assert default_ws.agent_idle_timeout_sec == 1200
    assert default_ws.verify_idle_timeout_sec == 1800
    assert default_ws.max_coding_continuations == 2

    # 2. Validation bounds: 30..86400 and 0..5
    ProjectConfig(coding_timeout_sec=30, review_timeout_sec=86400, max_coding_continuations=0)
    ProjectConfig(coding_timeout_sec=86400, review_timeout_sec=30, max_coding_continuations=5)

    for bad_kwargs in (
        {"coding_timeout_sec": 29},
        {"coding_timeout_sec": 86401},
        {"review_timeout_sec": 29},
        {"review_timeout_sec": 86401},
        {"max_coding_continuations": -1},
        {"max_coding_continuations": 6},
    ):
        with pytest.raises(ValueError):
            ProjectConfig(**bad_kwargs)

    # 3. Layered precedence: workspace -> project -> local global -> local project -> env
    ws_root = tmp_path / "timeout-ws"
    ws_cfg = WorkspaceConfig(
        coding_timeout_sec=2400,
        review_timeout_sec=1200,
        max_coding_continuations=3,
    )
    save_workspace_config(ws_root, ws_cfg)
    proj_dir = project_dir_path(ws_root, ws_cfg, "svc")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "svc",
                "repo_path": str(temp_repo),
                "coding_timeout_sec": 2100,
            }
        ),
        encoding="utf-8",
    )

    # Workspace inherited + project override
    ctx_base = load_workspace_project_context(ws_root, "svc", apply_overrides=False)
    assert ctx_base.config.coding_timeout_sec == 2100
    assert ctx_base.config.review_timeout_sec == 1200
    assert ctx_base.config.max_coding_continuations == 3

    # Local global + local per-project override
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "coding_timeout_sec": 2600,
                "review_timeout_sec": 600,
                "max_coding_continuations": 4,
                "projects": {
                    "svc": {
                        "review_timeout_sec": 750,
                        "max_coding_continuations": 1,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    ctx_local = load_workspace_project_context(ws_root, "svc", env={})
    assert ctx_local.config.coding_timeout_sec == 2600
    assert ctx_local.config.review_timeout_sec == 750
    assert ctx_local.config.max_coding_continuations == 1

    # Env vars beat local.yaml
    ctx_env = load_workspace_project_context(
        ws_root,
        "svc",
        env={
            ENV_CODING_TIMEOUT_SEC: "3600",
            ENV_REVIEW_TIMEOUT_SEC: "450",
            ENV_MAX_CODING_CONTINUATIONS: "0",
        },
    )
    assert ctx_env.config.coding_timeout_sec == 3600
    assert ctx_env.config.review_timeout_sec == 450
    assert ctx_env.config.max_coding_continuations == 0

    # Invalid / out-of-range env values raise ConfigError
    for bad_env in (
        {ENV_CODING_TIMEOUT_SEC: "not-an-int"},
        {ENV_CODING_TIMEOUT_SEC: "10"},
        {ENV_CODING_TIMEOUT_SEC: "86401"},
        {ENV_REVIEW_TIMEOUT_SEC: "abc"},
        {ENV_REVIEW_TIMEOUT_SEC: "29"},
        {ENV_REVIEW_TIMEOUT_SEC: "86401"},
        {ENV_MAX_CODING_CONTINUATIONS: "xyz"},
        {ENV_MAX_CODING_CONTINUATIONS: "-1"},
        {ENV_MAX_CODING_CONTINUATIONS: "6"},
    ):
        with pytest.raises(ConfigError):
            load_workspace_project_context(ws_root, "svc", env=bad_env)


def test_spec_frontmatter_timeout_overrides_clean_render_and_sqlite_migration(
    tmp_path: Path,
) -> None:
    # Unset timeout fields omit cleanly when rendered
    legacy_raw = """---
id: FEAT-017
title: Configurable timeouts
kind: feat
status: draft
target_branch: main
depends_on: []
allowed_paths:
  - forgecruise/
authorized_protected_paths: []
verify_cmd: null
---

## Goal
Keep default frontmatter serialization untouched when timeout overrides are unset.
"""
    spec = parse_spec_markdown(legacy_raw, slug="timeouts")
    assert spec.coding_timeout_sec is None
    assert spec.review_timeout_sec is None
    assert spec.max_coding_continuations is None

    rendered_default = render_spec_markdown(spec)
    assert "coding_timeout_sec:" not in rendered_default
    assert "review_timeout_sec:" not in rendered_default
    assert "max_coding_continuations:" not in rendered_default

    # Explicit overrides (including 0) serialize and parse cleanly
    explicit_spec = spec.model_copy(
        update={
            "coding_timeout_sec": 3000,
            "review_timeout_sec": 1200,
            "max_coding_continuations": 0,
        }
    )
    rendered_explicit = render_spec_markdown(explicit_spec)
    assert "coding_timeout_sec: 3000" in rendered_explicit
    assert "review_timeout_sec: 1200" in rendered_explicit
    assert "max_coding_continuations: 0" in rendered_explicit

    reparsed = parse_spec_markdown(rendered_explicit, slug="timeouts")
    assert reparsed.coding_timeout_sec == 3000
    assert reparsed.review_timeout_sec == 1200
    assert reparsed.max_coding_continuations == 0

    # Out-of-bounds frontmatter overrides fail validation
    with pytest.raises(SpecValidationError):
        parse_spec_markdown(
            legacy_raw.replace("verify_cmd: null", "verify_cmd: null\ncoding_timeout_sec: 15")
        )
    with pytest.raises(SpecValidationError):
        parse_spec_markdown(
            legacy_raw.replace("verify_cmd: null", "verify_cmd: null\nmax_coding_continuations: 9")
        )

    # ReviewRequest accepts timeout_sec and strictly forbids lessons / session_ref
    req = ReviewRequest(
        run_id="run-1",
        spec=reparsed,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        head_sha="b" * 40,
        diff_text="+x = 1\n",
        timeout_sec=1200,
    )
    assert req.timeout_sec == 1200
    assert "lessons" not in ReviewRequest.model_fields
    assert "session_ref" not in ReviewRequest.model_fields
    with pytest.raises(ValueError):
        ReviewRequest.model_validate({**req.model_dump(), "lessons": []})
    with pytest.raises(ValueError):
        ReviewRequest.model_validate({**req.model_dump(), "session_ref": "sess-1"})

    # SQLite legacy specs_index migration adds timeout columns without losing rows
    db_file = tmp_path / "pre-feat017.db"
    conn = sqlite3.connect(str(db_file))
    with conn:
        conn.executescript(
            """
            CREATE TABLE specs_index (
                id TEXT PRIMARY KEY,
                slug TEXT NOT NULL,
                title TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                target_branch TEXT NOT NULL,
                spec_review INTEGER NOT NULL,
                spec_approved INTEGER NOT NULL,
                depends_on_json TEXT NOT NULL,
                allowed_paths_json TEXT NOT NULL,
                authorized_protected_paths_json TEXT NOT NULL,
                verify_cmd TEXT,
                file_path TEXT NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0,
                body_markdown TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO specs_index (
                id, slug, title, kind, status, target_branch,
                spec_review, spec_approved, depends_on_json,
                allowed_paths_json, authorized_protected_paths_json,
                verify_cmd, file_path, archived, body_markdown, updated_at
            ) VALUES (
                'FEAT-017', 'timeouts', 'Legacy Spec', 'feat', 'ready', 'main',
                1, 1, '[]', '["forgecruise/"]', '[]', NULL,
                'specs/active/FEAT-017-timeouts/spec.md', 0,
                '## Goal\nLegacy\n', '2026-12-01T00:00:00Z'
            );
            """
        )
    conn.close()

    with RuntimeStore(db_file) as store:
        migrated = store.get_indexed_spec("FEAT-017")
        assert migrated is not None
        assert migrated.coding_timeout_sec is None
        assert migrated.review_timeout_sec is None
        assert migrated.max_coding_continuations is None

        store.upsert_spec(reparsed)
        reloaded = store.get_indexed_spec("FEAT-017")
        assert reloaded is not None
        assert reloaded.coding_timeout_sec == 3000
        assert reloaded.review_timeout_sec == 1200
        assert reloaded.max_coding_continuations == 0

        store.sync_specs([reparsed])
        resynced = store.get_indexed_spec("FEAT-017")
        assert resynced is not None
        assert resynced.coding_timeout_sec == 3000
        assert resynced.review_timeout_sec == 1200
        assert resynced.max_coding_continuations == 0


def test_orca_ade_and_review_runner_config_defaults_layering_and_env_overrides(
    temp_repo: Path, tmp_path: Path
) -> None:
    from forgecruise.config import (
        ENV_REVIEW_RUNNER,
        ENV_SANDBOX,
        OrcaConfig,
        SandboxKind,
    )

    # 1. Backward-compatible defaults on ProjectConfig & WorkspaceConfig
    default_proj = ProjectConfig()
    assert default_proj.sandbox == SandboxKind.GIT
    assert default_proj.runner == RunnerKind.MOCK
    assert default_proj.review_runner is None
    assert default_proj.review_model is None
    assert default_proj.orca is None

    default_ws = WorkspaceConfig()
    assert default_ws.sandbox == SandboxKind.GIT
    assert default_ws.review_runner is None
    assert default_ws.orca is None

    # 2. OrcaConfig defaults, stripping, and strict bounds
    orca_default = OrcaConfig()
    assert orca_default.coding_agent == "antigravity"
    assert orca_default.surface == "chat"
    assert orca_default.setup_policy == "skip"
    assert orca_default.turn_timeout_sec is None
    assert orca_default.poll_interval_sec == 2.0
    assert orca_default.keep_worktree_on_needs_human is True
    assert orca_default.auto_register_repo is True

    stripped = OrcaConfig(coding_agent="  codex  ", cli_bin="   ")
    assert stripped.coding_agent == "codex"
    assert stripped.cli_bin is None

    # Removed duplicate OrcaConfig.{coding_model, coding_effort} rejected via extra="forbid"
    from pydantic import ValidationError

    for legacy_orca in (
        {"coding_model": "gpt-5"},
        {"coding_effort": "high"},
        {"coding_model": "gpt-5", "coding_effort": "high"},
    ):
        with pytest.raises(ValidationError, match="coding_model|coding_effort"):
            OrcaConfig(**legacy_orca)  # type: ignore[arg-type]

    for bad_orca in (
        {"coding_agent": "   "},
        {"turn_timeout_sec": 29},
        {"turn_timeout_sec": 7201},
        {"poll_interval_sec": 0.1},
        {"poll_interval_sec": 31.0},
        {"surface": "browser"},
        {"setup_policy": "always"},
        {"unknown_field": True},
    ):
        with pytest.raises(ValueError):
            OrcaConfig(**bad_orca)

    # 3. Legacy single-repo config without ADE keys still loads cleanly
    save_config(temp_repo, ProjectConfig(project_name="legacy-repo", default_branch="main"))
    loaded_legacy = load_config(temp_repo, env={})
    assert loaded_legacy.sandbox == SandboxKind.GIT
    assert loaded_legacy.review_runner is None
    assert loaded_legacy.orca is None

    # 4. Multi-layer merging (workspace -> project -> local global -> local project -> env)
    ws_root = tmp_path / "orca-ws"
    ws_cfg = WorkspaceConfig(
        sandbox=SandboxKind.GIT,
        runner=RunnerKind.MOCK,
        coding_model="gpt-5",
        orca=OrcaConfig(coding_agent="codex", setup_policy="run"),
    )
    save_workspace_config(ws_root, ws_cfg)
    proj_dir = project_dir_path(ws_root, ws_cfg, "svc")
    proj_dir.mkdir(parents=True, exist_ok=True)
    # Reject duplicate orca.coding_effort in YAML with clear ConfigError
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "svc",
                "repo_path": str(temp_repo),
                "orca": {"coding_effort": "high"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="coding_effort"):
        load_workspace_project_context(ws_root, "svc", apply_overrides=False)

    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "svc",
                "repo_path": str(temp_repo),
                "coding_effort": "high",
            }
        ),
        encoding="utf-8",
    )

    ctx_base = load_workspace_project_context(ws_root, "svc", apply_overrides=False)
    assert ctx_base.config.sandbox == SandboxKind.GIT
    assert ctx_base.config.coding_model == "gpt-5"
    assert ctx_base.config.coding_effort == ReasoningEffort.HIGH
    assert ctx_base.config.orca is not None
    assert ctx_base.config.orca.coding_agent == "codex"
    assert ctx_base.config.orca.setup_policy == "run"

    # Local overrides switch machine to Orca coding + headless Antigravity review
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "sandbox": "orca",
                "runner": "orca",
                "review_runner": "antigravity",
                "review_model": "Gemini Neon (High)",
                "orca": {"cli_bin": "orca-ide", "turn_timeout_sec": 600},
                "projects": {
                    "svc": {
                        "orca": {"repo_selector": "id:repo-svc"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    ctx_local = load_workspace_project_context(ws_root, "svc", env={})
    assert ctx_local.config.sandbox == SandboxKind.ORCA
    assert ctx_local.config.runner == RunnerKind.ORCA
    assert ctx_local.config.review_runner == RunnerKind.ANTIGRAVITY
    assert ctx_local.config.review_model == "Gemini Neon (High)"
    assert ctx_local.config.orca is not None
    assert ctx_local.config.orca.cli_bin == "orca-ide"
    assert ctx_local.config.orca.turn_timeout_sec == 600
    assert ctx_local.config.orca.repo_selector == "id:repo-svc"
    # Preserved from lower workspace/project layers
    assert ctx_local.config.orca.coding_agent == "codex"
    assert ctx_local.config.coding_effort == ReasoningEffort.HIGH

    # Env overrides beat local.yaml
    ctx_env = load_workspace_project_context(
        ws_root,
        "svc",
        env={ENV_SANDBOX: "git", ENV_REVIEW_RUNNER: "codex"},
    )
    assert ctx_env.config.sandbox == SandboxKind.GIT
    assert ctx_env.config.review_runner == RunnerKind.CODEX

    # Invalid env overrides fail cleanly with ConfigError
    for bad_env in (
        {ENV_SANDBOX: "docker"},
        {ENV_REVIEW_RUNNER: "unknown"},
    ):
        with pytest.raises(ConfigError):
            load_workspace_project_context(ws_root, "svc", env=bad_env)


def test_orca_terminal_surface_rejected_after_all_config_layers_but_sandbox_allowed(
    temp_repo: Path, tmp_path: Path
) -> None:
    """Reject `runner: orca` and `converge_runner: orca` with `surface: terminal` post-merge."""
    from forgecruise.config import ENV_RUNNER, OrcaConfig, SandboxKind

    # 1. Single-repo: runner=orca or converge_runner=orca + surface=terminal fails closed
    for cfg_data, expected_label in (
        ({"runner": "orca", "orca": {"surface": "terminal"}}, "runner: orca"),
        (
            {"runner": "mock", "converge_runner": "orca", "orca": {"surface": "terminal"}},
            "converge_runner: orca",
        ),
    ):
        repo_bad = tmp_path / f"single-{expected_label.replace(': ', '-')}"
        (repo_bad / ".forgecruise").mkdir(parents=True)
        (repo_bad / ".forgecruise" / "config.yaml").write_text(
            yaml.safe_dump({"project_name": "p", **cfg_data}),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match="orca.surface: chat") as exc_info:
            load_config(repo_bad, env={})
        assert expected_label in str(exc_info.value)

    # 2. Single-repo: valid base (`sandbox: orca` + headless `codex` + `surface: terminal`),
    #    then `local.yaml` or `FORGECRUISE_RUNNER=orca` activates `runner: orca` -> ConfigError
    repo_layered = tmp_path / "single-layered"
    (repo_layered / ".forgecruise").mkdir(parents=True)
    (repo_layered / ".forgecruise" / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "project_name": "layered",
                "sandbox": "orca",
                "runner": "codex",
                "orca": {"surface": "terminal"},
            }
        ),
        encoding="utf-8",
    )
    loaded_headless = load_config(repo_layered, env={})
    assert loaded_headless.sandbox == SandboxKind.ORCA
    assert loaded_headless.runner == RunnerKind.CODEX
    assert loaded_headless.orca is not None and loaded_headless.orca.surface == "terminal"

    with pytest.raises(ConfigError, match="orca.surface: chat"):
        load_config(repo_layered, env={ENV_RUNNER: "orca"})

    local_overrides_path(repo_layered).write_text(
        yaml.safe_dump({"converge_runner": "orca"}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="converge_runner: orca"):
        load_config(repo_layered, env={})

    # 3. Single-repo: invalid base fixed by local.yaml (`surface: chat`) or env (`codex`) passes
    repo_fixed = tmp_path / "single-fixed"
    (repo_fixed / ".forgecruise").mkdir(parents=True)
    (repo_fixed / ".forgecruise" / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "project_name": "fixed",
                "runner": "orca",
                "orca": {"surface": "terminal"},
            }
        ),
        encoding="utf-8",
    )
    fixed_via_env = load_config(repo_fixed, env={ENV_RUNNER: "codex"})
    assert fixed_via_env.runner == RunnerKind.CODEX

    local_overrides_path(repo_fixed).write_text(
        yaml.safe_dump({"orca": {"surface": "chat"}}),
        encoding="utf-8",
    )
    fixed_via_local = load_config(repo_fixed, env={})
    assert fixed_via_local.runner == RunnerKind.ORCA
    assert fixed_via_local.orca is not None and fixed_via_local.orca.surface == "chat"

    # 4. Multi-project workspace: validation runs AFTER workspace + project + local + env merge
    ws_root = tmp_path / "ws-orca-surface"
    ws_cfg = WorkspaceConfig(
        sandbox=SandboxKind.ORCA,
        runner=RunnerKind.ORCA,
        orca=OrcaConfig(surface="terminal"),
    )
    save_workspace_config(ws_root, ws_cfg)
    proj_dir = project_dir_path(ws_root, ws_cfg, "svc")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump({"project_name": "svc", "repo_path": str(temp_repo)}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="orca.surface: chat"):
        load_workspace_project_context(ws_root, "svc", env={})

    # Local project override setting `surface: chat` resolves cleanly
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump({"projects": {"svc": {"orca": {"surface": "chat"}}}}),
        encoding="utf-8",
    )
    ctx_ok = load_workspace_project_context(ws_root, "svc", env={})
    assert ctx_ok.config.orca is not None and ctx_ok.config.orca.surface == "chat"

    # Local project override switching `converge_runner: orca` with terminal surface fails closed
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "runner": "antigravity",
                "projects": {"svc": {"converge_runner": "orca"}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="converge_runner: orca"):
        load_workspace_project_context(ws_root, "svc", env={})

    # Headless runner + sandbox: orca + surface: terminal succeeds cleanly
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump({"runner": "antigravity"}),
        encoding="utf-8",
    )
    ctx_headless = load_workspace_project_context(ws_root, "svc", env={})
    assert ctx_headless.config.sandbox == SandboxKind.ORCA
    assert ctx_headless.config.runner == RunnerKind.ANTIGRAVITY
    assert ctx_headless.config.orca is not None and ctx_headless.config.orca.surface == "terminal"


def test_removed_poc_gate_keys_raise_config_error_and_sqlite_tolerates_legacy_db(
    temp_repo: Path, tmp_path: Path
) -> None:
    # 1. Direct ReviewPolicyConfig rejects any legacy poc_* key via extra="forbid"
    from pydantic import ValidationError

    for bad_key, bad_val in (
        ("poc_gate_mode", "blocking_only"),
        ("poc_path_globs", ["forgecruise/**"]),
        ("poc_categories", ["correctness"]),
        ("poc_inconclusive_policy", "downgrade"),
        ("poc_timeout_sec", 120),
        ("poc_max_findings_per_round", 5),
        ("poc_test_cmd_template", "pytest -q {test_path}"),
    ):
        with pytest.raises(ValidationError, match=bad_key):
            ReviewPolicyConfig.model_validate({bad_key: bad_val})

    # 2. Single-repo config.yaml with poc_* raises ConfigError
    single_repo = tmp_path / "single-legacy-poc"
    (single_repo / ".forgecruise").mkdir(parents=True)
    (single_repo / ".forgecruise" / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "project_name": "legacy-single",
                "review_policy": {"poc_gate_mode": "blocking_only"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="poc_gate_mode"):
        load_config(single_repo, apply_overrides=False)

    # 3. Multi-project workspace.yaml / project config.yaml / local.yaml reject poc_* keys
    ws_root = tmp_path / "ws-poc-legacy"
    ws_cfg = WorkspaceConfig()
    save_workspace_config(ws_root, ws_cfg)
    proj_dir = project_dir_path(ws_root, ws_cfg, "demo")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "demo",
                "repo_path": str(temp_repo),
                "review_policy": {"poc_timeout_sec": 180},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="poc_timeout_sec"):
        load_workspace_project_context(ws_root, "demo", env={})

    # Clean project config + legacy poc_* inside local.yaml -> ConfigError
    project_config_path(proj_dir).write_text(
        yaml.safe_dump({"project_name": "demo", "repo_path": str(temp_repo)}),
        encoding="utf-8",
    )
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "projects": {
                    "demo": {
                        "review_policy": {"poc_inconclusive_policy": "downgrade"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="poc_inconclusive_policy"):
        load_workspace_project_context(ws_root, "demo", env={})

    # 4. Existing SQLite DB with legacy poc_status/poc_test_excerpt columns & legacy dispositions
    #    must remain readable and writable without crashing.
    db_file = tmp_path / "legacy-with-poc-cols.db"
    conn = sqlite3.connect(str(db_file))
    with conn:
        conn.executescript(
            """
            CREATE TABLE runs (
                id TEXT PRIMARY KEY,
                spec_id TEXT NOT NULL,
                phase TEXT NOT NULL,
                branch_name TEXT NOT NULL,
                target_branch TEXT NOT NULL,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE review_findings (
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                round_num INTEGER NOT NULL,
                severity TEXT NOT NULL,
                category TEXT NOT NULL,
                file_path TEXT,
                line INTEGER,
                title TEXT NOT NULL,
                detail TEXT NOT NULL,
                evidence_trace TEXT NOT NULL DEFAULT '',
                spec_clause TEXT,
                origin_finding_id TEXT,
                original_severity TEXT,
                disposition TEXT NOT NULL DEFAULT 'active',
                disposition_reason TEXT NOT NULL DEFAULT '',
                poc_status TEXT,
                poc_test_excerpt TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO runs (
                id, spec_id, phase, branch_name, target_branch, started_at, updated_at
            ) VALUES (
                'run-001', 'FIX-001', 'in_review', 'fc/FIX-001-legacy', 'main',
                '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
            );
            INSERT INTO review_findings (
                id, run_id, round_num, severity, category, file_path, line, title, detail,
                disposition, poc_status, poc_test_excerpt
            ) VALUES (
                'run-001-r0-f1', 'run-001', 0, 'minor', 'correctness',
                'app/service.py', 4, 'Legacy PoC row', 'Preserved across upgrade',
                'refuted_by_poc', 'refuted', 'old excerpt'
            );
            """
        )
    conn.close()

    with RuntimeStore(db_file) as store:
        rows = store.list_findings("run-001")
        assert len(rows) == 1
        assert rows[0].id == "run-001-r0-f1"
        assert rows[0].disposition == FindingDisposition.ACTIVE

        new_row = ReviewFinding(
            id="run-001-r0-f2",
            run_id="run-001",
            round_num=0,
            severity=FindingSeverity.MAJOR,
            category="correctness",
            file_path="app/calc.py",
            line=2,
            title="New finding on legacy DB",
            detail="Writes cleanly without poc columns.",
            disposition=FindingDisposition.ACTIVE,
        )
        store.add_findings([new_row])

    with RuntimeStore(db_file) as reopened:
        saved = {row.id: row for row in reopened.list_findings("run-001")}
        assert "run-001-r0-f2" in saved
        assert saved["run-001-r0-f2"].title == "New finding on legacy DB"


def test_concurrency_config_defaults_bounds_and_layered_override_precedence(
    temp_repo: Path, tmp_path: Path
) -> None:
    from forgecruise.config import MergeFreshnessPolicy, PathOverlapPolicy

    # 1. Backward-compatible defaults on ProjectConfig & WorkspaceConfig
    default_proj = ProjectConfig()
    assert default_proj.max_concurrent_runs == 2
    assert default_proj.max_concurrent_verify is None
    assert default_proj.max_concurrent_agent_calls is None
    assert default_proj.path_overlap_policy == PathOverlapPolicy.DEFER
    assert default_proj.merge_freshness_policy == MergeFreshnessPolicy.TRIAL_MERGE_VERIFY
    assert default_proj.shutdown_grace_sec == 60

    default_ws = WorkspaceConfig()
    assert default_ws.max_concurrent_verify is None
    assert default_ws.max_concurrent_agent_calls is None
    assert default_ws.path_overlap_policy == PathOverlapPolicy.DEFER
    assert default_ws.merge_freshness_policy == MergeFreshnessPolicy.TRIAL_MERGE_VERIFY
    assert default_ws.shutdown_grace_sec == 60

    # 2. Bounds validation
    for bad_kwargs in (
        {"max_concurrent_verify": 0},
        {"max_concurrent_verify": 33},
        {"max_concurrent_agent_calls": 0},
        {"max_concurrent_agent_calls": 65},
        {"shutdown_grace_sec": -1},
        {"shutdown_grace_sec": 3601},
        {"path_overlap_policy": "invalid"},
        {"merge_freshness_policy": "invalid"},
    ):
        with pytest.raises(ValueError):
            ProjectConfig(**bad_kwargs)
        with pytest.raises(ValueError):
            WorkspaceConfig(**bad_kwargs)

    # 3. Single-repo local.yaml override precedence
    save_config(tmp_path, ProjectConfig(project_name="single-concurrency"))
    local_overrides_path(tmp_path).write_text(
        yaml.safe_dump(
            {
                "max_concurrent_runs": 4,
                "max_concurrent_verify": 2,
                "max_concurrent_agent_calls": 6,
                "path_overlap_policy": "allow",
                "merge_freshness_policy": "merge_if_clean",
                "shutdown_grace_sec": 120,
            }
        ),
        encoding="utf-8",
    )
    single_loaded = load_config(tmp_path, env={})
    assert single_loaded.max_concurrent_runs == 4
    assert single_loaded.max_concurrent_verify == 2
    assert single_loaded.max_concurrent_agent_calls == 6
    assert single_loaded.path_overlap_policy == PathOverlapPolicy.ALLOW
    assert single_loaded.merge_freshness_policy == MergeFreshnessPolicy.MERGE_IF_CLEAN
    assert single_loaded.shutdown_grace_sec == 120

    # 4. Multi-project workspace -> project -> local global -> local project precedence
    ws_root = tmp_path / "ws-concurrency"
    ws_cfg = WorkspaceConfig(
        max_concurrent_runs=3,
        max_concurrent_verify=2,
        max_concurrent_agent_calls=8,
        path_overlap_policy=PathOverlapPolicy.ALLOW,
        merge_freshness_policy=MergeFreshnessPolicy.MERGE_IF_CLEAN,
        shutdown_grace_sec=90,
    )
    save_workspace_config(ws_root, ws_cfg)
    proj_dir = project_dir_path(ws_root, ws_cfg, "svc")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "svc",
                "repo_path": str(temp_repo),
                "max_concurrent_verify": 3,
                "path_overlap_policy": "defer",
            }
        ),
        encoding="utf-8",
    )

    ctx_no_local = load_workspace_project_context(ws_root, "svc", apply_overrides=False)
    assert ctx_no_local.config.max_concurrent_runs == 3
    assert ctx_no_local.config.max_concurrent_verify == 3
    assert ctx_no_local.config.max_concurrent_agent_calls == 8
    assert ctx_no_local.config.path_overlap_policy == PathOverlapPolicy.DEFER
    assert ctx_no_local.config.merge_freshness_policy == MergeFreshnessPolicy.MERGE_IF_CLEAN
    assert ctx_no_local.config.shutdown_grace_sec == 90

    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "max_concurrent_runs": 5,
                "max_concurrent_agent_calls": 10,
                "shutdown_grace_sec": 30,
                "projects": {
                    "svc": {
                        "max_concurrent_verify": 1,
                        "merge_freshness_policy": "trial_merge_verify",
                        "shutdown_grace_sec": 15,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    ctx_with_local = load_workspace_project_context(ws_root, "svc", env={})
    assert ctx_with_local.config.max_concurrent_runs == 5
    assert ctx_with_local.config.max_concurrent_verify == 1
    assert ctx_with_local.config.max_concurrent_agent_calls == 10
    assert ctx_with_local.config.path_overlap_policy == PathOverlapPolicy.DEFER
    assert ctx_with_local.config.merge_freshness_policy == MergeFreshnessPolicy.TRIAL_MERGE_VERIFY
    assert ctx_with_local.config.shutdown_grace_sec == 15


def test_pr_report_config_defaults_layered_overrides_and_validation(
    tmp_path: Path, temp_repo: Path
) -> None:
    # 1. Defaults
    cfg = ProjectConfig()
    assert isinstance(cfg.pr_report, PrReportConfig)
    assert cfg.pr_report.format == "structured"
    assert cfg.pr_report.include_diff_summary is True
    assert cfg.pr_report.max_changed_files_listed == 30
    assert cfg.pr_report.max_body_bytes == 48 * 1024
    assert cfg.pr_report.refresh_after_convergence is True
    assert cfg.pr_report.enable_coding_notes is True

    # 2. `pr_report: null` normalizes cleanly to defaults
    null_cfg = ProjectConfig.model_validate({"project_name": "demo", "pr_report": None})
    assert null_cfg.pr_report == PrReportConfig()

    # 3. Unknown key and non-mapping rejected
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ProjectConfig.model_validate({"pr_report": {"unknown_key": True}})
    with pytest.raises(ConfigError, match="pr_report"):
        ProjectConfig.model_validate({"pr_report": True})

    # 4. Layered precedence: workspace -> project -> local global -> local project
    ws_root = tmp_path / "ws-pr-report"
    ws_cfg = WorkspaceConfig(
        pr_report=PrReportConfig(
            format="structured",
            max_changed_files_listed=40,
            refresh_after_convergence=False,
        )
    )
    assert ws_cfg.pr_report.max_changed_files_listed == 40
    save_workspace_config(ws_root, ws_cfg)

    proj_dir = project_dir_path(ws_root, ws_cfg, "svc")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "svc",
                "repo_path": str(temp_repo),
                "pr_report": {
                    "max_changed_files_listed": 25,
                    "enable_coding_notes": False,
                },
            }
        ),
        encoding="utf-8",
    )

    ctx_no_local = load_workspace_project_context(ws_root, "svc", apply_overrides=False)
    assert ctx_no_local.config.pr_report.format == "structured"
    assert ctx_no_local.config.pr_report.max_changed_files_listed == 25
    assert ctx_no_local.config.pr_report.refresh_after_convergence is False
    assert ctx_no_local.config.pr_report.enable_coding_notes is False

    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "pr_report": {
                    "refresh_after_convergence": True,
                    "max_body_bytes": 16384,
                },
                "projects": {
                    "svc": {
                        "pr_report": {
                            "format": "minimal",
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    ctx_with_local = load_workspace_project_context(ws_root, "svc", env={})
    assert ctx_with_local.config.pr_report.format == "minimal"
    assert ctx_with_local.config.pr_report.max_changed_files_listed == 25
    assert ctx_with_local.config.pr_report.refresh_after_convergence is True
    assert ctx_with_local.config.pr_report.max_body_bytes == 16384
    assert ctx_with_local.config.pr_report.enable_coding_notes is False

    # 5. Local overlay rejects unknown nested pr_report key cleanly
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump({"pr_report": {"bogus_flag": 1}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="bogus_flag"):
        load_workspace_project_context(ws_root, "svc", env={})


def test_verify_env_and_retry_config_validation_and_source_layering(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Verify policy defaults, bounds, allowlist, local-only source guards, and key-only errors."""
    from pydantic import ValidationError

    # 1. Safe defaults
    cfg = ProjectConfig()
    assert cfg.verify_env_allowlist == []
    assert cfg.verify_transient_retries == 0
    assert cfg.verify_total_budget_sec is None
    assert cfg.verify_proxy_url is None
    assert cfg.verify_cache_dir is None

    # 2. Retry bounds 0..3 and budget bounds
    for ok_retries in (0, 1, 2, 3):
        assert ProjectConfig(verify_transient_retries=ok_retries).verify_transient_retries == (
            ok_retries
        )
    for bad_retries in (-1, 4, True):
        with pytest.raises(ValidationError):
            ProjectConfig(verify_transient_retries=bad_retries)  # type: ignore[arg-type]

    assert ProjectConfig(verify_total_budget_sec=120).verify_total_budget_sec == 120
    for bad_budget in (0, -5, True):
        with pytest.raises(ValidationError):
            ProjectConfig(verify_total_budget_sec=bad_budget)  # type: ignore[arg-type]

    # 3. Allowlist accepts exact 8 keys (deduplicated) and rejects any other key
    valid_allow = ProjectConfig(
        verify_env_allowlist=[
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "no_proxy",
            "npm_config_cache",
            "npm_config_prefer_offline",
            "HTTP_PROXY",
        ]
    )
    assert len(valid_allow.verify_env_allowlist) == 8
    for forbidden in ("LD_PRELOAD", "NODE_OPTIONS", "NPM_TOKEN", "PATH", "HOME", "GH_TOKEN"):
        with pytest.raises(ConfigError, match=forbidden):
            ProjectConfig(verify_env_allowlist=[forbidden])

    # 4. Key-only error messages on invalid proxy URL or cache dir (never leak values/credentials)
    for bad_proxy_val in (
        "http://user:topsecret99@127.0.0.1:10808",
        "http://[topsecret99]:8080",
        "http://topsecret99[bad:8080",
        "http://host\u2100topsecret99:8080",
    ):
        with pytest.raises(ConfigError) as proxy_exc:
            ProjectConfig(verify_proxy_url=bad_proxy_val)
        assert "verify_proxy_url" in str(proxy_exc.value)
        assert "topsecret99" not in str(proxy_exc.value)
        assert "127.0.0.1" not in str(proxy_exc.value)
        assert bad_proxy_val not in str(proxy_exc.value)

    with pytest.raises(ConfigError) as cache_exc:
        ProjectConfig(verify_cache_dir="../relative_secret_cache")
    assert "verify_cache_dir" in str(cache_exc.value)
    assert "relative_secret_cache" not in str(cache_exc.value)

    # 5. Single-repo config.yaml rejects local-only proxy/cache keys; local.yaml accepts them
    single_repo = tmp_path / "single-repo"
    single_repo.mkdir()
    bad_single_cfg = single_repo / ".forgecruise" / "config.yaml"
    bad_single_cfg.parent.mkdir(parents=True, exist_ok=True)
    bad_single_cfg.write_text(
        yaml.safe_dump(
            {
                "project_name": "demo",
                "verify_proxy_url": "http://127.0.0.1:10808",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="verify_proxy_url") as single_exc:
        load_config(single_repo)
    assert "10808" not in str(single_exc.value)

    bad_single_cfg.write_text(
        yaml.safe_dump(
            {
                "project_name": "demo",
                "verify_env_allowlist": ["HTTP_PROXY", "npm_config_cache"],
                "verify_transient_retries": 1,
                "verify_total_budget_sec": 450,
            }
        ),
        encoding="utf-8",
    )
    local_overrides_path(single_repo).write_text(
        yaml.safe_dump(
            {
                "verify_proxy_url": "http://127.0.0.1:10808",
                "verify_cache_dir": "/var/cache/fc-npm",
            }
        ),
        encoding="utf-8",
    )
    loaded_single = load_config(single_repo, env={})
    assert loaded_single.verify_env_allowlist == ["HTTP_PROXY", "npm_config_cache"]
    assert loaded_single.verify_transient_retries == 1
    assert loaded_single.verify_total_budget_sec == 450
    assert loaded_single.verify_proxy_url == "http://127.0.0.1:10808"
    assert loaded_single.verify_cache_dir == "/var/cache/fc-npm"

    # 6. Multi-project workspace.yaml & project config.yaml reject local-only fields
    ws_root = tmp_path / "ws-verify"
    ws_cfg = WorkspaceConfig(
        verify_env_allowlist=["HTTP_PROXY", "HTTPS_PROXY"],
        verify_transient_retries=1,
        verify_total_budget_sec=600,
    )
    save_workspace_config(ws_root, ws_cfg)
    proj_dir = project_dir_path(ws_root, ws_cfg, "web")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "web",
                "repo_path": str(temp_repo),
                "verify_cache_dir": "/var/cache/forbidden-in-shared",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="verify_cache_dir") as proj_exc:
        load_workspace_project_context(ws_root, "web", env={})
    assert "forbidden-in-shared" not in str(proj_exc.value)

    with pytest.raises(ConfigError, match="verify_proxy_url"):
        WorkspaceConfig.model_validate({"verify_proxy_url": "http://127.0.0.1:10808"})
    with pytest.raises(ConfigError, match="verify_cache_dir"):
        WorkspaceConfig.model_validate({"defaults": {"verify_cache_dir": "/var/cache/npm"}})

    # 7. Valid layered resolution: workspace -> project -> local global -> local projects.<id>
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "web",
                "repo_path": str(temp_repo),
                "verify_env_allowlist": [
                    "HTTP_PROXY",
                    "npm_config_cache",
                    "npm_config_prefer_offline",
                ],
                "verify_transient_retries": 2,
            }
        ),
        encoding="utf-8",
    )
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "verify_proxy_url": "http://127.0.0.1:10808",
                "verify_cache_dir": "/var/cache/global-npm",
                "projects": {
                    "web": {
                        "verify_cache_dir": "/var/cache/web-npm",
                        "verify_total_budget_sec": 420,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    ctx_layered = load_workspace_project_context(ws_root, "web", env={})
    assert ctx_layered.config.verify_env_allowlist == [
        "HTTP_PROXY",
        "npm_config_cache",
        "npm_config_prefer_offline",
    ]
    assert ctx_layered.config.verify_transient_retries == 2
    assert ctx_layered.config.verify_total_budget_sec == 420
    assert ctx_layered.config.verify_proxy_url == "http://127.0.0.1:10808"
    assert ctx_layered.config.verify_cache_dir == "/var/cache/web-npm"

    # Invalid proxy URL in local.yaml reports key name only (including urlsplit ValueError cases)
    for bad_local_proxy in (
        "http://user:pw_leak_test@127.0.0.1:8080",
        "http://[pw_leak_test]:8080",
        "http://pw_leak_test[bad:8080",
    ):
        local_overrides_path(ws_root).write_text(
            yaml.safe_dump({"verify_proxy_url": bad_local_proxy}),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError) as local_bad_exc:
            load_workspace_project_context(ws_root, "web", env={})
        assert "verify_proxy_url" in str(local_bad_exc.value)
        assert "pw_leak_test" not in str(local_bad_exc.value)
        assert bad_local_proxy not in str(local_bad_exc.value)


def test_auto_resolve_conflicts_config_validation_and_promotion_exclusion(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Validate `auto_resolve_conflicts` / `max_conflict_resolve_rounds` & promotion exclusion."""
    from forgecruise.config import AllowedPathsMode, BoundaryPolicyConfig
    from forgecruise.engine._conflict_resolve import (
        is_conflict_auto_resolve_eligible,
        is_promotion_spec,
    )
    from forgecruise.models import SpecContract
    from pydantic import ValidationError

    # Defaults on ProjectConfig & WorkspaceConfig
    default_cfg = ProjectConfig()
    assert default_cfg.auto_resolve_conflicts is True
    assert default_cfg.max_conflict_resolve_rounds == 2

    ws_cfg = WorkspaceConfig(auto_resolve_conflicts=False, max_conflict_resolve_rounds=3)
    assert ws_cfg.auto_resolve_conflicts is False
    assert ws_cfg.max_conflict_resolve_rounds == 3

    # Range & bool rejection
    for bad_rounds in (-1, 4, True, False):
        with pytest.raises((ValidationError, ValueError)):
            ProjectConfig(max_conflict_resolve_rounds=bad_rounds)  # type: ignore[arg-type]

    for valid_rounds in (0, 1, 2, 3):
        cfg_ok = ProjectConfig(max_conflict_resolve_rounds=valid_rounds)
        assert cfg_ok.max_conflict_resolve_rounds == valid_rounds

    # Layered resolution via workspace.yaml -> project config.yaml -> local.yaml
    ws_root = tmp_path / "ws-conflict-cfg"
    save_workspace_config(
        ws_root, WorkspaceConfig(auto_resolve_conflicts=True, max_conflict_resolve_rounds=3)
    )
    proj_dir = project_dir_path(ws_root, ws_cfg, "core")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "core",
                "repo_path": str(temp_repo),
                "max_conflict_resolve_rounds": 1,
            }
        ),
        encoding="utf-8",
    )
    ctx = load_workspace_project_context(ws_root, "core", env={})
    assert ctx.config.auto_resolve_conflicts is True
    assert ctx.config.max_conflict_resolve_rounds == 1

    # Unified live-envelope eligibility matrix: regular specs, semantic promotions,
    # prefix-only PROMOTE-*, empty envelopes (even under advisory mode), and config toggles.
    regular_spec = SpecContract(
        id="FEAT-058",
        slug="auto-resolve",
        title="Regular feature",
        kind=SpecKind.FEAT,
        allowed_paths=["app/"],
    )
    empty_allowed_spec = regular_spec.model_copy(update={"allowed_paths": []})
    semantic_promo = SpecContract(
        id="FEAT-099",
        slug="semantic-promo",
        title="Semantic promotion without PROMOTE prefix",
        kind=SpecKind.FEAT,
        promote_from="feat/integration",
        target_branch="main",
        allowed_paths=["app/"],
    )
    semantic_promo_empty = semantic_promo.model_copy(update={"allowed_paths": []})
    live_promo_envelope = semantic_promo_empty.model_copy(update={"allowed_paths": ["app/mod.py"]})
    empty_promo_envelope = semantic_promo.model_copy(update={"allowed_paths": []})
    prefix_promo = SpecContract(
        id="PROMOTE-010",
        slug="prefix-promo",
        title="PROMOTE prefix spec",
        kind=SpecKind.FEAT,
        target_branch="main",
        allowed_paths=["app/"],
    )
    advisory_cfg = default_cfg.model_copy(
        update={
            "boundary_policy": BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.ADVISORY)
        }
    )

    assert is_promotion_spec(regular_spec) is False
    assert is_promotion_spec(semantic_promo) is True
    assert is_promotion_spec(prefix_promo) is True

    # Regular specs
    assert is_conflict_auto_resolve_eligible(default_cfg, regular_spec) is True
    assert is_conflict_auto_resolve_eligible(default_cfg, empty_allowed_spec) is False
    assert is_conflict_auto_resolve_eligible(advisory_cfg, empty_allowed_spec) is False

    # Semantic promotions require promotion_autofix + non-empty live eval_spec.allowed_paths
    assert (
        is_conflict_auto_resolve_eligible(
            default_cfg, semantic_promo_empty, eval_spec=live_promo_envelope
        )
        is True
    )
    assert is_conflict_auto_resolve_eligible(default_cfg, semantic_promo) is True
    assert is_conflict_auto_resolve_eligible(default_cfg, semantic_promo_empty) is False
    assert (
        is_conflict_auto_resolve_eligible(
            default_cfg, semantic_promo, eval_spec=empty_promo_envelope
        )
        is False
    )
    assert (
        is_conflict_auto_resolve_eligible(
            advisory_cfg, semantic_promo, eval_spec=empty_promo_envelope
        )
        is False
    )
    assert (
        is_conflict_auto_resolve_eligible(
            default_cfg.model_copy(update={"promotion_autofix": False}),
            semantic_promo_empty,
            eval_spec=live_promo_envelope,
        )
        is False
    )

    # Prefix-only PROMOTE-* without promote_from stays rejected fail-closed
    assert is_conflict_auto_resolve_eligible(default_cfg, prefix_promo) is False
    assert (
        is_conflict_auto_resolve_eligible(default_cfg, prefix_promo, eval_spec=live_promo_envelope)
        is False
    )

    # Global config switches apply to both regular and semantic promotion specs
    assert (
        is_conflict_auto_resolve_eligible(
            default_cfg.model_copy(update={"auto_resolve_conflicts": False}), regular_spec
        )
        is False
    )
    assert (
        is_conflict_auto_resolve_eligible(
            default_cfg.model_copy(update={"auto_resolve_conflicts": False}),
            semantic_promo_empty,
            eval_spec=live_promo_envelope,
        )
        is False
    )
    assert (
        is_conflict_auto_resolve_eligible(
            default_cfg.model_copy(update={"max_conflict_resolve_rounds": 0}), regular_spec
        )
        is False
    )
    assert (
        is_conflict_auto_resolve_eligible(
            default_cfg.model_copy(update={"max_conflict_resolve_rounds": 0}),
            semantic_promo_empty,
            eval_spec=live_promo_envelope,
        )
        is False
    )


def test_safe_load_yaml_loader_resolution_fallback_and_wrappers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify `_yaml.safe_load_yaml` parity across `CSafeLoader` and `SafeLoader` fallback."""
    from forgecruise._yaml import _resolve_safe_loader, safe_load_yaml

    # 1. Dynamic loader selection: prefer CSafeLoader when present, fall back cleanly when absent
    if hasattr(yaml, "CSafeLoader"):
        assert _resolve_safe_loader() is yaml.CSafeLoader

    with monkeypatch.context() as mp:
        mp.delattr(yaml, "CSafeLoader", raising=False)
        assert _resolve_safe_loader() is yaml.SafeLoader

    with monkeypatch.context() as mp:
        mp.setattr(yaml, "CSafeLoader", None)
        assert _resolve_safe_loader() is yaml.SafeLoader

    # 2. Exercise identical safe parsing, Unicode/BOM, unsafe tag rejection, and wrapper errors
    #    on both CSafeLoader (when installed) and monkeypatched SafeLoader fallback.
    modes: list[str] = ["fallback_safe"]
    if hasattr(yaml, "CSafeLoader"):
        modes.insert(0, "csafe")

    sample_doc = (
        "\ufeff"
        "id: FIX-001\n"
        "title: '中文 / 日本語 / 🚀'\n"
        "count: 42\n"
        "ratio: 1.5\n"
        "enabled: true\n"
        "optional: null\n"
        "items:\n"
        "  - alpha\n"
        "  - beta\n"
        "dup: first\n"
        "dup: second\n"
    )
    valid_spec_raw = (
        "\ufeff---\n"
        "id: FIX-001\n"
        "title: 'Unicode Spec 测试'\n"
        "kind: fix\n"
        "status: draft\n"
        "target_branch: main\n"
        "allowed_paths:\n"
        "  - forgecruise/\n"
        "---\n\n"
        "## Goal\n"
        "Verify safe YAML loading.\n"
    )
    bad_spec_raw = "---\nid: [unclosed\n---\n\n## Goal\nMalformed.\n"
    unsafe_spec_raw = "---\nid: !!python/object/apply:os.system ['id']\n---\n\n## Goal\nUnsafe.\n"

    parsed_by_mode: dict[str, object] = {}
    for mode in modes:
        with monkeypatch.context() as mp:
            if mode == "fallback_safe":
                mp.delattr(yaml, "CSafeLoader", raising=False)
                assert _resolve_safe_loader() is yaml.SafeLoader
            else:
                assert _resolve_safe_loader() is yaml.CSafeLoader

            # Mappings, lists, scalars, Unicode, BOM, and last-key-wins semantics
            parsed = safe_load_yaml(sample_doc)
            assert parsed == {
                "id": "FIX-001",
                "title": "中文 / 日本語 / 🚀",
                "count": 42,
                "ratio": 1.5,
                "enabled": True,
                "optional": None,
                "items": ["alpha", "beta"],
                "dup": "second",
            }
            parsed_by_mode[mode] = parsed

            # Empty / comment-only inputs -> None
            assert safe_load_yaml("") is None
            assert safe_load_yaml("   \n# comment only\n") is None

            # Unsafe YAML construction tags rejected on both loader paths
            for unsafe_raw in (
                "!!python/object/apply:os.system ['echo pwned']",
                "!!python/tuple [1, 2]",
            ):
                with pytest.raises(yaml.YAMLError):
                    safe_load_yaml(unsafe_raw)

            # Spec parsing + _read_frontmatter_id wrapper behavior
            spec = parse_spec_markdown(valid_spec_raw, slug="unicode-spec")
            assert spec.id == "FIX-001"
            assert spec.title == "Unicode Spec 测试"

            with pytest.raises(SpecValidationError, match="Invalid YAML frontmatter"):
                parse_spec_markdown(bad_spec_raw, slug="bad-spec")
            with pytest.raises(SpecValidationError, match="Invalid YAML frontmatter"):
                parse_spec_markdown(unsafe_spec_raw, slug="unsafe-spec")

            repo_dir = tmp_path / f"yaml-mode-{mode}"
            repo_dir.mkdir()
            spec_store = FilesystemSpecStore(repo_dir / "specs", repo_root=repo_dir)
            spec_store.ensure_dirs()
            good_file = spec_store.active_dir / "FIX-001-unicode" / "spec.md"
            good_file.parent.mkdir(parents=True)
            good_file.write_text(valid_spec_raw, encoding="utf-8")
            assert spec_store._read_frontmatter_id(good_file) == "FIX-001"

            bad_file = spec_store.active_dir / "FIX-002-bad" / "spec.md"
            bad_file.parent.mkdir(parents=True)
            bad_file.write_text(bad_spec_raw, encoding="utf-8")
            assert spec_store._read_frontmatter_id(bad_file) is None

            unsafe_file = spec_store.active_dir / "FIX-003-unsafe" / "spec.md"
            unsafe_file.parent.mkdir(parents=True)
            unsafe_file.write_text(unsafe_spec_raw, encoding="utf-8")
            assert spec_store._read_frontmatter_id(unsafe_file) is None

            # Config loading + ConfigError wrapping on malformed/unsafe YAML
            cfg_file = repo_dir / ".forgecruise" / "config.yaml"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(
                "\ufeffproject_name: 'demo-中文'\ndefault_branch: main\n",
                encoding="utf-8",
            )
            loaded_cfg = load_config(repo_dir, apply_overrides=False)
            assert loaded_cfg.project_name == "demo-中文"

            cfg_file.write_text("project_name: [unclosed\n", encoding="utf-8")
            with pytest.raises(ConfigError, match="Invalid YAML"):
                load_config(repo_dir, apply_overrides=False)

            cfg_file.write_text(
                "project_name: !!python/object/apply:os.system ['id']\n",
                encoding="utf-8",
            )
            with pytest.raises(ConfigError, match="Invalid YAML"):
                load_config(repo_dir, apply_overrides=False)

    if len(parsed_by_mode) == 2:
        assert parsed_by_mode["csafe"] == parsed_by_mode["fallback_safe"]


def test_council_unavailable_seat_policy_config_validation_and_no_fallback_models(
    tmp_path: Path,
) -> None:
    """CouncilPolicyConfig validates unavailable_seat_policy and forbids model fallback keys."""
    from forgecruise.config import (
        CouncilMemberConfig,
        CouncilPolicyConfig,
        ReviewPolicyConfig,
        deep_merge_config_dicts,
    )
    from pydantic import ValidationError

    # 1. Default is peer_runner; whitespace/case normalization works
    default_cfg = CouncilPolicyConfig()
    assert default_cfg.unavailable_seat_policy == "peer_runner"

    normalized = CouncilPolicyConfig.model_validate(
        {"mode": " BLOCKING ", "unavailable_seat_policy": " FAIL_CLOSED "}
    )
    assert normalized.mode == "blocking"
    assert normalized.unavailable_seat_policy == "fail_closed"

    with pytest.raises(ValidationError):
        CouncilPolicyConfig.model_validate({"unavailable_seat_policy": "downgrade_model"})

    # 2. Strict no-model-downgrade invariant: fallback_models / model_candidates forbidden
    for forbidden_key in ("fallback_models", "model_candidates"):
        with pytest.raises(ValidationError):
            CouncilMemberConfig.model_validate(
                {"runner": "codex", "model": "gpt-6.3-astra", forbidden_key: ["gpt-6-luna"]}
            )
        with pytest.raises(ValidationError):
            CouncilPolicyConfig.model_validate({forbidden_key: ["gpt-6-luna"]})

    # 3. Layered deep_merge_config_dicts override & council: null / members: [] preservation
    base = {
        "review_policy": {
            "council": {
                "mode": "blocking",
                "unavailable_seat_policy": "peer_runner",
                "members": [{"runner": "codex", "model": "gpt-6.3-astra"}],
            }
        }
    }
    override = {
        "review_policy": {
            "council": {
                "unavailable_seat_policy": "fail_closed",
                "members": [],
            }
        }
    }
    merged = deep_merge_config_dicts(base, override)
    rp = ReviewPolicyConfig.model_validate(merged["review_policy"])
    assert rp.council.mode == "blocking"
    assert rp.council.unavailable_seat_policy == "fail_closed"
    assert rp.council.members == []

    null_council = ReviewPolicyConfig.model_validate({"council": None})
    assert null_council.council.unavailable_seat_policy == "peer_runner"
    assert null_council.council.members == []


def test_verify_timeout_sec_validation_normalization_precedence_and_legacy_compat(
    temp_repo: Path, tmp_path: Path
) -> None:
    """Validate verify_timeout_sec bounds, YAML int coercion, legacy compat, and precedence."""
    from pydantic import ValidationError

    # 1. Defaults (7200s) and LocalOverridesConfig does not shadow defaults
    assert ProjectConfig().verify_timeout_sec == 7200
    assert WorkspaceConfig().verify_timeout_sec == 7200
    assert "verify_timeout_sec" not in LocalOverridesConfig.model_fields
    assert LocalOverridesConfig().verify_timeout_sec is None

    # 2. Boundary values (29/30/86400/86401) and coexistence with smaller verify_total_budget_sec
    assert ProjectConfig(verify_timeout_sec=30).verify_timeout_sec == 30
    assert ProjectConfig(verify_timeout_sec=86400).verify_timeout_sec == 86400
    assert ProjectConfig(verify_total_budget_sec=86400).verify_total_budget_sec == 86400
    cfg_smaller_budget = ProjectConfig(verify_timeout_sec=600, verify_total_budget_sec=240)
    assert cfg_smaller_budget.verify_timeout_sec == 600
    assert cfg_smaller_budget.verify_total_budget_sec == 240

    for bad_val in (29, 86401, True, False, None, 600.5, "600.5", "abc", float("inf")):
        with pytest.raises(ValidationError):
            ProjectConfig(verify_timeout_sec=bad_val)  # type: ignore[arg-type]

    # 3. Integral string and integral float YAML normalization
    assert ProjectConfig.model_validate({"verify_timeout_sec": "600"}).verify_timeout_sec == 600
    assert ProjectConfig.model_validate({"verify_timeout_sec": " 450 "}).verify_timeout_sec == 450
    assert ProjectConfig.model_validate({"verify_timeout_sec": 600.0}).verify_timeout_sec == 600
    assert type(ProjectConfig.model_validate({"verify_timeout_sec": 600.0}).verify_timeout_sec) is (
        int
    )

    # 4. Unknown-key rejection on ProjectConfig, WorkspaceConfig, and LocalOverridesConfig
    with pytest.raises(ValidationError):
        ProjectConfig.model_validate({"verify_timeout_seconds": 600})
    with pytest.raises(ValidationError):
        WorkspaceConfig.model_validate({"verify_timeout_seconds": 600})
    with pytest.raises(ConfigError, match="verify_timeout_seconds"):
        LocalOverridesConfig.model_validate({"verify_timeout_seconds": 600})

    # 5. Single-repo legacy config without key -> 7200, local override, env override, disabled
    single_repo = tmp_path / "single-verify-timeout"
    single_cfg_path = single_repo / ".forgecruise" / "config.yaml"
    single_cfg_path.parent.mkdir(parents=True, exist_ok=True)
    single_cfg_path.write_text(
        yaml.safe_dump({"project_name": "legacy-single", "default_branch": "main"}),
        encoding="utf-8",
    )
    assert load_config(single_repo, env={}).verify_timeout_sec == 7200

    # Explicit config value is NOT shadowed when local.yaml omits verify_timeout_sec
    single_cfg_path.write_text(
        yaml.safe_dump({"project_name": "single", "verify_timeout_sec": "480"}),
        encoding="utf-8",
    )
    local_overrides_path(single_repo).write_text(
        yaml.safe_dump({"owner_filter": "dennis"}),
        encoding="utf-8",
    )
    assert load_config(single_repo, env={}).verify_timeout_sec == 480

    # Local override wins over config.yaml; env wins over local.yaml; apply_overrides=False skips
    local_overrides_path(single_repo).write_text(
        yaml.safe_dump({"verify_timeout_sec": 600.0}),
        encoding="utf-8",
    )
    assert load_config(single_repo, env={}).verify_timeout_sec == 600
    assert load_config(single_repo, env={ENV_VERIFY_TIMEOUT_SEC: "900"}).verify_timeout_sec == 900
    assert (
        load_config(
            single_repo,
            apply_overrides=False,
            env={ENV_VERIFY_TIMEOUT_SEC: "900"},
        ).verify_timeout_sec
        == 480
    )

    # Null in local.yaml fails closed
    local_overrides_path(single_repo).write_text(
        yaml.safe_dump({"verify_timeout_sec": None}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="verify_timeout_sec"):
        load_config(single_repo, env={})

    # 6. Multi-project precedence:
    #    workspace defaults -> project -> global local -> case-insensitive project local -> env
    ws_root = tmp_path / "ws-verify-timeout"
    ws_cfg_path = ws_root / ".forgecruise" / "workspace.yaml"
    ws_cfg_path.parent.mkdir(parents=True, exist_ok=True)
    # Legacy workspace + project omitting verify_timeout_sec -> default 7200
    ws_cfg_path.write_text(yaml.safe_dump({"projects_dir": "projects"}), encoding="utf-8")
    proj_dir = ws_root / "projects" / "web"
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump({"project_name": "web", "repo_path": str(temp_repo)}),
        encoding="utf-8",
    )
    assert load_workspace_project_context(ws_root, "web", env={}).config.verify_timeout_sec == 7200

    # Layer 1: workspace defaults block
    ws_cfg_path.write_text(
        yaml.safe_dump({"projects_dir": "projects", "defaults": {"verify_timeout_sec": 420}}),
        encoding="utf-8",
    )
    assert load_workspace_project_context(ws_root, "web", env={}).config.verify_timeout_sec == 420

    # Layer 2: project config overrides workspace defaults
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "web",
                "repo_path": str(temp_repo),
                "verify_timeout_sec": 540,
            }
        ),
        encoding="utf-8",
    )
    # Unrelated local.yaml does not shadow project value
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump({"owner_filter": "alice"}),
        encoding="utf-8",
    )
    assert load_workspace_project_context(ws_root, "web", env={}).config.verify_timeout_sec == 540

    # Layer 3a: global local override
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump({"verify_timeout_sec": 600}),
        encoding="utf-8",
    )
    assert load_workspace_project_context(ws_root, "web", env={}).config.verify_timeout_sec == 600

    # Layer 3b: case-insensitive project local override beats global local
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "verify_timeout_sec": 600,
                "projects": {
                    "WEB": {
                        "verify_timeout_sec": "720",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert load_workspace_project_context(ws_root, "web", env={}).config.verify_timeout_sec == 720

    # Layer 4: FORGECRUISE_VERIFY_TIMEOUT_SEC beats project local
    assert (
        load_workspace_project_context(
            ws_root,
            "web",
            env={ENV_VERIFY_TIMEOUT_SEC: "1200"},
        ).config.verify_timeout_sec
        == 1200
    )

    # Overrides disabled returns project-level value (540)
    assert (
        load_workspace_project_context(
            ws_root,
            "web",
            apply_overrides=False,
            env={ENV_VERIFY_TIMEOUT_SEC: "1200"},
        ).config.verify_timeout_sec
        == 540
    )

    # Invalid / out-of-range env values raise ConfigError naming ENV_VERIFY_TIMEOUT_SEC
    for bad_env_val in ("29", "86401", "not-an-int", "600.5", "true"):
        with pytest.raises(ConfigError, match=ENV_VERIFY_TIMEOUT_SEC):
            load_workspace_project_context(
                ws_root,
                "web",
                env={ENV_VERIFY_TIMEOUT_SEC: bad_env_val},
            )


def test_idle_timeout_config_validation_zero_disable_persistence_and_layering(
    temp_repo: Path, tmp_path: Path
) -> None:
    """FEAT-073: agent/verify idle watchdogs accept 0 (persisted losslessly) or 30..86400."""
    from forgecruise.config import save_config, save_project_config
    from pydantic import ValidationError

    # 1. Valid sentinel 0 and bounds 30..86400; rejects 1..29, negatives, >86400, bool, None
    assert (
        ProjectConfig(agent_idle_timeout_sec=0, verify_idle_timeout_sec=0).agent_idle_timeout_sec
        == 0
    )
    assert (
        ProjectConfig(
            agent_idle_timeout_sec=30, verify_idle_timeout_sec=86400
        ).verify_idle_timeout_sec
        == 86400
    )
    assert ProjectConfig.model_validate({"agent_idle_timeout_sec": "0"}).agent_idle_timeout_sec == 0
    assert (
        ProjectConfig.model_validate({"verify_idle_timeout_sec": 60.0}).verify_idle_timeout_sec
        == 60
    )

    for field_name in ("agent_idle_timeout_sec", "verify_idle_timeout_sec"):
        for bad_val in (-1, 1, 29, 86401, True, False, None, 45.5, "abc"):
            with pytest.raises(ValidationError):
                ProjectConfig(**{field_name: bad_val})  # type: ignore[arg-type]

    # 2. Lossless YAML round-trip of 0 through save_config (exclude_none=True keeps 0)
    single_repo = tmp_path / "idle-zero-single"
    save_config(
        single_repo,
        ProjectConfig(
            project_name="idle-zero",
            agent_idle_timeout_sec=0,
            verify_idle_timeout_sec=0,
        ),
    )
    reloaded_single = load_config(single_repo, env={})
    assert reloaded_single.agent_idle_timeout_sec == 0
    assert reloaded_single.verify_idle_timeout_sec == 0

    # 3. Multi-project workspace -> project -> local layering with 0 persistence
    ws_root = tmp_path / "idle-zero-ws"
    ws_cfg = WorkspaceConfig(agent_idle_timeout_sec=900, verify_idle_timeout_sec=1500)
    save_workspace_config(ws_root, ws_cfg)
    proj_dir = project_dir_path(ws_root, ws_cfg, "api")
    save_project_config(
        proj_dir,
        ProjectConfig(
            project_name="api",
            repo_path=str(temp_repo),
            agent_idle_timeout_sec=0,
            verify_idle_timeout_sec=600,
        ),
    )
    ctx_proj = load_workspace_project_context(ws_root, "api", env={})
    assert ctx_proj.config.agent_idle_timeout_sec == 0
    assert ctx_proj.config.verify_idle_timeout_sec == 600

    local_overrides_path(ws_root).write_text(
        yaml.safe_dump({"projects": {"api": {"verify_idle_timeout_sec": 0}}}),
        encoding="utf-8",
    )
    ctx_local = load_workspace_project_context(ws_root, "api", env={})
    assert ctx_local.config.agent_idle_timeout_sec == 0
    assert ctx_local.config.verify_idle_timeout_sec == 0


def test_approval_policy_config_defaults_layered_inheritance_and_validation(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Verify ApprovalPolicyConfig defaults, blank-entry rejection, and multi-layer merging."""
    from pydantic import ValidationError

    # 1. Defaults and canonical stripping/deduplication
    cfg = ProjectConfig()
    assert cfg.approval_policy == ApprovalPolicyConfig()
    assert cfg.approval_policy.authorized_approvers == []
    assert cfg.approval_policy.ignore_bot_approvers is True
    assert cfg.approval_policy.bot_accounts == []

    deduped = ApprovalPolicyConfig(
        authorized_approvers=[" Alice ", "alice", "BOB"],
        bot_accounts=[" svc-bot ", "SVC-BOT", "ci[bot]"],
    )
    assert deduped.authorized_approvers == ["Alice", "BOB"]
    assert deduped.bot_accounts == ["svc-bot", "ci[bot]"]

    # 2. Blank / whitespace-only entries rejected before normalization (never collapse to allow-all)
    for bad_list in ([""], ["   "], ["alice", "  "], ["\t\n"]):
        with pytest.raises(ValidationError, match="authorized_approvers"):
            ApprovalPolicyConfig(authorized_approvers=bad_list)
        with pytest.raises(ValidationError, match="bot_accounts"):
            ApprovalPolicyConfig(bot_accounts=bad_list)

    # 3. `approval_policy: null` resets to defaults; unknown nested keys and scalars fail closed
    assert ProjectConfig.model_validate({"approval_policy": None}).approval_policy == (
        ApprovalPolicyConfig()
    )
    with pytest.raises(ValidationError):
        ProjectConfig.model_validate({"approval_policy": {"unknown_key": True}})
    with pytest.raises(ConfigError, match="approval_policy"):
        ProjectConfig.model_validate({"approval_policy": True})

    # 4. MergeStrategy.SQUASH_FF_ONLY supported in ProjectConfig and Spec frontmatter
    ff_cfg = ProjectConfig(default_merge_strategy=MergeStrategy.SQUASH_FF_ONLY)
    assert ff_cfg.default_merge_strategy == MergeStrategy.SQUASH_FF_ONLY
    ff_spec = parse_spec_markdown(
        """---
id: FEAT-062
title: Bitbucket squash ff only
kind: feat
merge_strategy: squash_ff_only
---

## Goal
Use squash_ff_only.
"""
    )
    assert ff_spec.merge_strategy == MergeStrategy.SQUASH_FF_ONLY

    # 5. Workspace flat + defaults -> project -> local global -> local per-project inheritance
    ws_root = tmp_path / "ws-approval"
    ws_cfg_file = ws_root / ".forgecruise" / "workspace.yaml"
    ws_cfg_file.parent.mkdir(parents=True, exist_ok=True)
    ws_cfg_file.write_text(
        yaml.safe_dump(
            {
                "projects_dir": "projects",
                "defaults": {
                    "approval_policy": {
                        "authorized_approvers": ["ws-default-lead"],
                        "ignore_bot_approvers": False,
                        "bot_accounts": ["ws-bot"],
                    }
                },
                # Flat workspace key overrides `defaults` block selectively
                "approval_policy": {
                    "ignore_bot_approvers": True,
                },
            }
        ),
        encoding="utf-8",
    )

    proj_dir = ws_root / "projects" / "svc"
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "svc",
                "repo_path": str(temp_repo),
                "approval_policy": {
                    # List replaces as a unit, while bot_accounts & ignore_bot_approvers inherit
                    "authorized_approvers": ["alice", "bob"],
                },
            }
        ),
        encoding="utf-8",
    )

    ctx_proj = load_workspace_project_context(ws_root, "svc", apply_overrides=False)
    assert ctx_proj.config.approval_policy.authorized_approvers == ["alice", "bob"]
    assert ctx_proj.config.approval_policy.ignore_bot_approvers is True
    assert ctx_proj.config.approval_policy.bot_accounts == ["ws-bot"]

    # Local global + per-project (case-insensitive) partial overrides
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "approval_policy": {
                    "bot_accounts": ["local-global-bot"],
                },
                "projects": {
                    "SVC": {
                        "approval_policy": {
                            "ignore_bot_approvers": False,
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    ctx_local = load_workspace_project_context(ws_root, "svc", env={})
    assert ctx_local.config.approval_policy.authorized_approvers == ["alice", "bob"]
    assert ctx_local.config.approval_policy.ignore_bot_approvers is False
    assert ctx_local.config.approval_policy.bot_accounts == ["local-global-bot"]

    # Explicit empty list clears inherited allowlist; null nested field resets to default
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "projects": {
                    "svc": {
                        "approval_policy": {
                            "authorized_approvers": [],
                            "bot_accounts": None,
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    ctx_cleared = load_workspace_project_context(ws_root, "svc", env={})
    assert ctx_cleared.config.approval_policy.authorized_approvers == []
    assert ctx_cleared.config.approval_policy.bot_accounts == []
    assert ctx_cleared.config.approval_policy.ignore_bot_approvers is True

    # Top-level `approval_policy: null` in local resets entire section to defaults
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump({"approval_policy": None}),
        encoding="utf-8",
    )
    ctx_reset = load_workspace_project_context(ws_root, "svc", env={})
    assert ctx_reset.config.approval_policy == ApprovalPolicyConfig()

    # Unknown nested key in local.yaml fails closed
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump({"approval_policy": {"bogus": True}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="bogus"):
        load_workspace_project_context(ws_root, "svc", env={})

    # Blank entry in local.yaml fails closed
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump({"approval_policy": {"authorized_approvers": ["   "]}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="approval_policy"):
        load_workspace_project_context(ws_root, "svc", env={})


def test_verify_profiles_and_local_only_verify_env_passthrough_layering(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Validate `verify_profiles` rules, list replacement, and `verify_env_passthrough` guards."""
    from forgecruise.config import VerifyProfileRule
    from pydantic import ValidationError

    # 1. VerifyProfileRule validation (extra=forbid, non-empty name/branches, unique names, bounds)
    with pytest.raises(ValidationError):
        VerifyProfileRule.model_validate({"name": "p1", "branches": ["main"], "unknown_key": 1})
    with pytest.raises(ValidationError):
        VerifyProfileRule(name="   ", branches=["main"])
    with pytest.raises(ValidationError):
        VerifyProfileRule(name="p1", branches=[])
    with pytest.raises(ValidationError):
        VerifyProfileRule(name="p1", branches=["  "])
    for bad_timeout in (29, 86401, True, False):
        with pytest.raises(ValidationError):
            VerifyProfileRule(
                name="p1",
                branches=["main"],
                timeout_sec=bad_timeout,  # type: ignore[arg-type]
            )
    assert (
        VerifyProfileRule(name="p-max", branches=["main"], timeout_sec=86400).timeout_sec == 86400
    )
    with pytest.raises(ValidationError, match="Duplicate verify_profiles"):
        ProjectConfig(
            verify_profiles=[
                VerifyProfileRule(name="dup", branches=["main"]),
                VerifyProfileRule(name="dup", branches=["dev/*"]),
            ]
        )

    # 2. Workspace flat/defaults -> project list replacement -> local.yaml override
    ws_root = tmp_path / "ws-vprof"
    ws_file = ws_root / ".forgecruise" / "workspace.yaml"
    ws_file.parent.mkdir(parents=True, exist_ok=True)
    ws_file.write_text(
        yaml.safe_dump(
            {
                "projects_dir": "projects",
                "defaults": {
                    "verify_profiles": [
                        {
                            "name": "ws-default",
                            "branches": ["main"],
                            "default_verify_cmd": "pytest -q",
                            "timeout_sec": "420",
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    proj_dir = ws_root / "projects" / "app"
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump({"project_name": "app", "repo_path": str(temp_repo)}),
        encoding="utf-8",
    )
    ctx_inherited = load_workspace_project_context(ws_root, "app", env={})
    assert [r.name for r in ctx_inherited.config.verify_profiles] == ["ws-default"]
    assert ctx_inherited.config.verify_profiles[0].timeout_sec == 420

    # Project list replaces workspace list as a unit
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "app",
                "repo_path": str(temp_repo),
                "verify_profiles": [
                    {
                        "name": "proj-rel",
                        "branches": ["release/*"],
                        "converge_verify_cmd": "pytest -m release",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump({"verify_env_passthrough": ["ROS_DISTRO"]}),
        encoding="utf-8",
    )
    ctx_replaced = load_workspace_project_context(ws_root, "app", env={})
    assert [r.name for r in ctx_replaced.config.verify_profiles] == ["proj-rel"]
    assert ctx_replaced.config.verify_env_passthrough == ["ROS_DISTRO"]

    # save_config never serializes local-only keys into tracked config.yaml
    single_repo = tmp_path / "single-save"
    single_repo.mkdir()
    save_config(
        single_repo,
        ProjectConfig(
            project_name="saved",
            verify_env_passthrough=["ROS_DISTRO"],
            verify_proxy_url="http://127.0.0.1:8080",
        ),
    )
    saved_text = (single_repo / ".forgecruise" / "config.yaml").read_text(encoding="utf-8")
    assert "verify_env_passthrough" not in saved_text
    assert "verify_proxy_url" not in saved_text
    assert load_config(single_repo, env={}).verify_env_passthrough == []

    # WorkspaceConfig(defaults=ProjectConfig()) succeeds when local-only fields are unset,
    # round-trips cleanly, and still rejects explicitly populated/set local-only fields.
    ws_from_default_model = WorkspaceConfig(defaults=ProjectConfig())
    assert ws_from_default_model.defaults.verify_env_passthrough == []
    assert "verify_env_passthrough" not in ws_from_default_model.defaults.model_fields_set

    ws_roundtrip = WorkspaceConfig(defaults=ws_from_default_model.defaults)
    assert ws_roundtrip.defaults.verify_env_passthrough == []

    ws_custom_timeout = WorkspaceConfig(defaults=ProjectConfig(verify_timeout_sec=180))
    assert ws_custom_timeout.defaults.verify_timeout_sec == 180
    assert ws_custom_timeout.defaults.verify_env_passthrough == []

    with pytest.raises(ConfigError, match="verify_env_passthrough"):
        WorkspaceConfig(defaults=ProjectConfig(verify_env_passthrough=["ROS_DISTRO"]))
    with pytest.raises(ConfigError, match="verify_env_passthrough"):
        WorkspaceConfig(defaults=ProjectConfig(verify_env_passthrough=[]))
    with pytest.raises(ConfigError, match="verify_proxy_url"):
        WorkspaceConfig(defaults=ProjectConfig(verify_proxy_url="http://127.0.0.1:8080"))


def test_branch_policy_and_new_spec_fields_validation(temp_repo: Path) -> None:
    """Validate BranchPolicyRule, SpecKind.SPIKE, merge_after, and backport_targets/of."""
    from forgecruise.config import BranchPolicyRule

    cfg = ProjectConfig(
        branch_policies=[
            BranchPolicyRule(
                branches=["release/*"],
                allowed_kinds=[SpecKind.FIX],
                allow_promotion=False,
                require_human_approval=True,
                auto_merge=False,
                merge_strategy=MergeStrategy.REBASE,
                promotion_merge_strategy=MergeStrategy.MERGE,
                default_backport_targets=["main"],
            )
        ]
    )
    save_config(temp_repo, cfg)
    reloaded = load_config(temp_repo)
    assert len(reloaded.branch_policies) == 1
    assert reloaded.branch_policies[0].allowed_kinds == [SpecKind.FIX]
    assert reloaded.branch_policies[0].default_backport_targets == ["main"]

    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, reloaded), repo_root=temp_repo)
    spike = spec_store.create_spec(
        kind=SpecKind.SPIKE,
        slug="spike-validation",
        title="Spike defaults and validation",
        target_branch="main",
        backport_targets=["release/1.0"],
    )
    assert spike.kind == SpecKind.SPIKE
    assert spike.spec_review is False

    # backport_of unknown spec fails check_spec
    bad_bp = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="bad-bp",
        title="Bad backport ref",
        backport_of="FIX-999",
    )
    assert any("backport_of" in err for err in spec_store.check_spec(bad_bp.id))


def test_local_only_notifications_and_webhook_trigger_layering(
    tmp_path: Path,
    temp_repo: Path,
) -> None:
    """`notifications` and `webhook_trigger` merge from local.yaml and reject tracked configs."""
    ws_root = tmp_path / "ws-notif-layer"
    save_workspace_config(ws_root, WorkspaceConfig(projects_dir="projects"))
    proj_dir = project_dir_path(ws_root, WorkspaceConfig(projects_dir="projects"), "api")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump({"project_name": "api", "repo_path": str(temp_repo)}),
        encoding="utf-8",
    )
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "notifications": {
                    "stall_threshold_sec": 90,
                    "dedupe_window_sec": 45,
                    "sinks": [
                        {
                            "type": "webhook",
                            "url": "https://hooks.example.com/events",
                            "secret_env": "HOOK_SECRET",
                        }
                    ],
                },
                "webhook_trigger": {
                    "enabled": True,
                    "provider": "github",
                    "secret_env": "GH_WH_SECRET",
                    "bind_host": "127.0.0.1",
                    "bind_port": 8799,
                },
            }
        ),
        encoding="utf-8",
    )

    ctx = load_workspace_project_context(ws_root, "api", env={})
    assert ctx.config.notifications is not None
    assert ctx.config.notifications.stall_threshold_sec == 90
    assert ctx.config.webhook_trigger is not None
    assert ctx.config.webhook_trigger.bind_port == 8799
    assert "HOOK_SECRET" in ctx.config.configured_credential_env_keys()
    assert "GH_WH_SECRET" in ctx.config.configured_credential_env_keys()

    # Forbid webhook/notifier secret env keys in verify_env_passthrough
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "verify_env_passthrough": ["CUSTOM_SIGNING_ENV"],
                "webhook_trigger": {
                    "enabled": True,
                    "provider": "github",
                    "secret_env": "CUSTOM_SIGNING_ENV",
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="CUSTOM_SIGNING_ENV"):
        load_workspace_project_context(ws_root, "api", env={})


def test_guarded_spec_registry_deep_copy_stacked_idempotent_and_exact_path_isolation(
    temp_repo: Path,
) -> None:
    """Guarded snapshots serve exact-path deep copies across tamper vectors only for exact path."""
    import shutil

    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)

    guarded_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        spec_id="FIX-001",
        slug="alpha",
        title="Guarded primary spec",
        verify_cmd="pytest -q",
        spec_review=False,
    )
    sibling_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        spec_id="FIX-001-002",
        slug="beta",
        title="Distinct prefix-sharing sibling",
        verify_cmd="pytest -q",
        spec_review=False,
    )
    # Non-guarded directory without spec.md must continue to be ignored cleanly.
    (spec_store.active_dir / "empty-scratch-dir").mkdir(parents=True, exist_ok=True)

    guarded_path = spec_store.resolve_spec_path(guarded_spec)
    sibling_path = spec_store.resolve_spec_path(sibling_spec)
    original_guarded_bytes = guarded_path.read_bytes()
    original_sibling_bytes = sibling_path.read_bytes()

    snap_in = spec_store.get_spec("FIX-001")
    token1 = spec_store.register_guarded_spec(guarded_path, snap_in)
    # Mutating caller's input after registration must not mutate stored snapshot.
    snap_in.allowed_paths.append("mutated-by-caller/")
    assert "mutated-by-caller/" not in spec_store.get_spec("FIX-001").allowed_paths

    # Deep copy on read: mutating returned contract must not pollute subsequent reads.
    first_read = spec_store.get_spec("FIX-001")
    first_read.allowed_paths.append("mutated-by-reader/")
    assert "mutated-by-reader/" not in spec_store.get_spec("FIX-001").allowed_paths

    # Stacked / reentrant registration on the exact same canonical path.
    token2 = spec_store.register_guarded_spec(
        guarded_path.resolve(), first_read.model_copy(update={"allowed_paths": []})
    )

    # 1. Truncated / empty file.
    guarded_path.write_text("", encoding="utf-8")
    assert spec_store.get_spec("FIX-001").verify_cmd == "pytest -q"
    assert [s.id for s in spec_store.list_specs()] == ["FIX-001", "FIX-001-002"]
    assert spec_store._load_spec_file(guarded_path, archived=False).verify_cmd == "pytest -q"

    # 2. Broken YAML frontmatter.
    guarded_path.write_text("---\n[broken: yaml\n", encoding="utf-8")
    assert spec_store.get_spec("FIX-001").verify_cmd == "pytest -q"

    # 3. Syntactically valid tamper (`spec_approved: true`, weakened `verify_cmd`).
    tampered_text = (
        original_guarded_bytes.decode("utf-8")
        .replace("pytest -q", "echo ok")
        .replace("spec_review: false", "spec_review: false\nspec_approved: true")
    )
    parsed_tampered = parse_spec_markdown(tampered_text, slug="alpha")
    assert parsed_tampered.verify_cmd == "echo ok"
    assert parsed_tampered.spec_approved is True
    guarded_path.write_text(tampered_text, encoding="utf-8")
    served = spec_store.get_spec("FIX-001")
    assert served.verify_cmd == "pytest -q"
    assert served.spec_approved is False

    # 4. Deleted `spec.md` file and deleted parent directory.
    guarded_path.unlink()
    assert [s.id for s in spec_store.list_specs()] == ["FIX-001", "FIX-001-002"]
    assert spec_store.get_spec("FIX-001").verify_cmd == "pytest -q"
    assert spec_store.resolve_spec_path(guarded_spec) == guarded_path

    shutil.rmtree(guarded_path.parent)
    assert [s.id for s in spec_store.list_specs()] == ["FIX-001", "FIX-001-002"]
    assert spec_store.get_spec("FIX-001").verify_cmd == "pytest -q"
    assert spec_store.resolve_spec_path(guarded_spec) == guarded_path

    # 5. Exact-path isolation: guarding FIX-001-alpha/spec.md never masks FIX-001-002-beta/spec.md.
    sibling_path.write_text("---\n[broken: sibling\n", encoding="utf-8")
    with pytest.raises(SpecValidationError):
        spec_store.list_specs()
    with pytest.raises(SpecValidationError):
        spec_store.get_spec("FIX-001-002")
    with pytest.raises(SpecValidationError):
        spec_store.get_spec("FIX-001")
    sibling_path.write_bytes(original_sibling_bytes)

    # Restore guarded file with tampered text to verify stacked unregister & idempotency.
    guarded_path.parent.mkdir(parents=True, exist_ok=True)
    guarded_path.write_text(tampered_text, encoding="utf-8")

    # Unregister token2 (twice — idempotent): token1 must still protect reads.
    spec_store.unregister_guarded_spec(guarded_path, token2)
    spec_store.unregister_guarded_spec(guarded_path, token2)
    still_guarded = spec_store.get_spec("FIX-001")
    assert still_guarded.verify_cmd == "pytest -q"
    assert still_guarded.spec_approved is False

    # Unregister token1 (twice — idempotent): disk truth is now read normally again.
    spec_store.unregister_guarded_spec(guarded_path, token1)
    spec_store.unregister_guarded_spec(guarded_path, token1)
    disk_now = spec_store.get_spec("FIX-001")
    assert disk_now.verify_cmd == "echo ok"
    assert disk_now.spec_approved is True

    # Non-guarded invalid spec fails closed after guard release.
    guarded_path.write_text("", encoding="utf-8")
    with pytest.raises(SpecValidationError):
        spec_store.list_specs()
    with pytest.raises(SpecValidationError):
        spec_store.get_spec("FIX-001")
    guarded_path.write_bytes(original_guarded_bytes)
    assert spec_store.get_spec("FIX-001").verify_cmd == "pytest -q"


def test_save_config_and_workspace_strip_worktree_root_and_local_verify_executor_keys(
    tmp_path: Path,
) -> None:
    """Tracked YAML serializers omit `worktree_root` and local-only `verify_executor` keys."""
    from forgecruise.config import (
        HostReadOnlyMount,
        VerifyExecutorConfig,
        VerifyExecutorMode,
        WorkspaceConfig,
        load_config,
        load_workspace_config,
        save_config,
        save_project_config,
        save_workspace_config,
    )

    pinned = "ghcr.io/example/test@sha256:" + "b" * 64
    cfg = ProjectConfig(
        project_name="demo",
        worktree_root=str(tmp_path / "wt-local"),
        verify_executor=VerifyExecutorConfig(
            mode=VerifyExecutorMode.DOCKER_RUN,
            image=pinned,
            user="1000:1000",
            docker_bin="/usr/bin/docker",
            extra_ro_mounts=[HostReadOnlyMount(host_path="/opt/ro", container_path="/ro/data")],
        ),
    )

    single = tmp_path / "single"
    save_config(single, cfg)
    reloaded_single = load_config(single, apply_overrides=False)
    assert reloaded_single.worktree_root is None
    assert reloaded_single.verify_executor.mode == VerifyExecutorMode.DOCKER_RUN
    assert reloaded_single.verify_executor.image == pinned
    assert reloaded_single.verify_executor.user is None
    assert reloaded_single.verify_executor.docker_bin is None
    assert reloaded_single.verify_executor.extra_ro_mounts == []

    ws = tmp_path / "ws"
    ws_cfg = WorkspaceConfig(
        projects_dir="projects",
        defaults={"verify_executor": {"mode": "docker_run", "network": "none"}},
    )
    save_workspace_config(ws, ws_cfg)
    reloaded_ws = load_workspace_config(ws)
    assert reloaded_ws.defaults.verify_executor.mode == VerifyExecutorMode.DOCKER_RUN
    assert reloaded_ws.defaults.verify_executor.image is None

    proj_dir = ws / "projects" / "demo"
    save_project_config(proj_dir, cfg)
    raw_proj = yaml.safe_load((proj_dir / "config.yaml").read_text(encoding="utf-8"))
    assert "worktree_root" not in raw_proj
    assert "user" not in raw_proj["verify_executor"]
    assert "docker_bin" not in raw_proj["verify_executor"]
    assert "extra_ro_mounts" not in raw_proj["verify_executor"]


def test_lesson_policy_config_defaults_layering_null_strip_and_validation(tmp_path: Path) -> None:
    """FEAT-069: LessonPolicyConfig layers across workspace -> project -> local with null-strip."""
    import yaml
    from forgecruise.config import (
        ConfigError,
        LessonPolicyConfig,
        ProjectConfig,
        WorkspaceConfig,
        load_workspace_project_context,
        local_overrides_path,
        save_workspace_config,
    )

    default_lp = LessonPolicyConfig()
    assert default_lp.max_injected_lessons == 8
    assert default_lp.max_injected_bytes == 6144
    assert default_lp.dormant_min_runs == 15
    assert default_lp.candidate_stale_days == 30
    assert default_lp.high_churn_commits == 20
    assert default_lp.high_churn_min_repo_fraction == 0.0
    assert default_lp.churn_window_days == 90
    assert default_lp.ineffective_min_injections == 3
    assert default_lp.ineffective_recurrence_rate == 0.5
    assert default_lp.graduation_min_injections == 6
    assert default_lp.deprecation_observation_runs == 5

    # Null-strip normalization falls back to field defaults.
    stripped = LessonPolicyConfig.model_validate(
        {"max_injected_lessons": None, "max_injected_bytes": 4096}
    )
    assert stripped.max_injected_lessons == 8
    assert stripped.max_injected_bytes == 4096

    # Reject unknown keys and out-of-range values.
    with pytest.raises(ValueError):
        LessonPolicyConfig.model_validate({"unknown_key": 1})
    with pytest.raises(ValueError):
        LessonPolicyConfig(max_injected_bytes=128)
    with pytest.raises(ValueError):
        LessonPolicyConfig(ineffective_recurrence_rate=0.0)

    # Workspace -> Project -> Local layering + null clearing.
    ws = tmp_path / "lp-ws"
    ws.mkdir()
    save_workspace_config(
        ws,
        WorkspaceConfig(
            defaults={
                "lesson_policy": {
                    "max_injected_lessons": 6,
                    "max_injected_bytes": 8192,
                    "dormant_min_runs": 20,
                }
            }
        ),
    )
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    proj_dir = ws / "projects" / "alpha"
    proj_dir.mkdir(parents=True)
    (proj_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "project_name": "alpha",
                "repo_path": str(repo_dir),
                "lesson_policy": {"max_injected_lessons": 4},
            }
        ),
        encoding="utf-8",
    )
    local_overrides_path(ws).write_text(
        yaml.safe_dump({"lesson_policy": {"dormant_min_runs": 12, "max_injected_bytes": None}}),
        encoding="utf-8",
    )
    ctx = load_workspace_project_context(ws, "alpha")
    assert ctx.config.lesson_policy.max_injected_lessons == 4
    assert ctx.config.lesson_policy.max_injected_bytes == 6144  # cleared to default via null-strip
    assert ctx.config.lesson_policy.dormant_min_runs == 12

    # Unknown nested key in local.yaml raises ConfigError cleanly.
    local_overrides_path(ws).write_text(
        yaml.safe_dump({"lesson_policy": {"bogus_threshold": 9}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="bogus_threshold"):
        load_workspace_project_context(ws, "alpha")

    # ProjectConfig(lesson_policy=None) resets cleanly to default LessonPolicyConfig.
    reset_cfg = ProjectConfig.model_validate({"project_name": "demo", "lesson_policy": None})
    assert reset_cfg.lesson_policy == LessonPolicyConfig()

    # FIX-042: high_churn_min_repo_fraction backward compatibility, layering, null-strip, bounds.
    assert LessonPolicyConfig(high_churn_min_repo_fraction=0.0).high_churn_min_repo_fraction == 0.0
    assert (
        LessonPolicyConfig(high_churn_min_repo_fraction=0.25).high_churn_min_repo_fraction == 0.25
    )
    assert LessonPolicyConfig(high_churn_min_repo_fraction=1.0).high_churn_min_repo_fraction == 1.0
    stripped_frac = LessonPolicyConfig.model_validate({"high_churn_min_repo_fraction": None})
    assert stripped_frac.high_churn_min_repo_fraction == 0.0
    for bad_fraction in (-0.01, 1.01, float("nan"), float("inf"), True, False):
        with pytest.raises(ValueError):
            LessonPolicyConfig.model_validate({"high_churn_min_repo_fraction": bad_fraction})

    # Partial local overlay layering preserves inherited fraction and supports null clearing.
    save_workspace_config(
        ws,
        WorkspaceConfig(
            defaults={
                "lesson_policy": {
                    "high_churn_commits": 25,
                    "high_churn_min_repo_fraction": 0.2,
                }
            }
        ),
    )
    local_overrides_path(ws).write_text(
        yaml.safe_dump({"lesson_policy": {"dormant_min_runs": 10}}),
        encoding="utf-8",
    )
    ctx_frac = load_workspace_project_context(ws, "alpha")
    assert ctx_frac.config.lesson_policy.high_churn_commits == 25
    assert ctx_frac.config.lesson_policy.high_churn_min_repo_fraction == 0.2
    assert ctx_frac.config.lesson_policy.dormant_min_runs == 10
    local_overrides_path(ws).write_text(
        yaml.safe_dump({"lesson_policy": {"high_churn_min_repo_fraction": None}}),
        encoding="utf-8",
    )
    ctx_cleared = load_workspace_project_context(ws, "alpha")
    assert ctx_cleared.config.lesson_policy.high_churn_min_repo_fraction == 0.0


def test_orca_cli_bin_local_only_rejection_stripping_and_provenance(
    tmp_path: Path,
    temp_repo: Path,
) -> None:
    """FIX-036: Reject tracked orca.cli_bin, strip on saves, enforce local.yaml provenance."""
    import subprocess

    from forgecruise.config import (
        OrcaConfig,
        load_local_overrides,
        save_config,
        save_project_config,
    )

    # 1. Single-repo `.forgecruise/config.yaml` rejects orca.cli_bin (value & explicit null)
    for raw_orca in ({"cli_bin": "/tmp/evil"}, {"cli_bin": None, "coding_agent": "codex"}):
        repo = tmp_path / f"single-{len(raw_orca)}"
        cfg_file = repo / ".forgecruise" / "config.yaml"
        cfg_file.parent.mkdir(parents=True)
        cfg_file.write_text(
            yaml.safe_dump({"project_name": "demo", "orca": raw_orca}),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match="orca.cli_bin"):
            load_config(repo, env={})

    # 2. WorkspaceConfig rejects raw/defaults/null and typed ProjectConfig defaults
    for bad_ws_payload in (
        {"orca": {"cli_bin": "/tmp/evil"}},
        {"orca": {"cli_bin": None}},
        {"defaults": {"orca": {"cli_bin": "/tmp/evil"}}},
        {"defaults": {"orca": {"cli_bin": None}}},
        {"defaults": ProjectConfig(orca=OrcaConfig(cli_bin="/tmp/evil"))},
        {"defaults": ProjectConfig(orca=OrcaConfig(cli_bin=None))},
    ):
        with pytest.raises(ConfigError, match="orca.cli_bin"):
            WorkspaceConfig.model_validate(bad_ws_payload)

    # 3. workspace.yaml and projects/<id>/config.yaml reject orca.cli_bin on disk
    ws_root = tmp_path / "ws-orca-local"
    save_workspace_config(ws_root, WorkspaceConfig(orca=OrcaConfig(environment="shared")))
    proj_dir = project_dir_path(ws_root, WorkspaceConfig(), "svc")
    proj_dir.mkdir(parents=True)
    for raw_orca in ({"cli_bin": "/tmp/evil"}, {"cli_bin": None}):
        project_config_path(proj_dir).write_text(
            yaml.safe_dump({"project_name": "svc", "repo_path": str(temp_repo), "orca": raw_orca}),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match="orca.cli_bin"):
            load_workspace_project_context(ws_root, "svc", env={})

    # 4. Tracked saves (`save_config`, `save_project_config`, `to_flat_dict`) strip orca.cli_bin
    save_repo = tmp_path / "save-strip-repo"
    save_repo.mkdir()
    save_config(
        save_repo,
        ProjectConfig(
            project_name="strip-test",
            orca=OrcaConfig(cli_bin="/local/only/orca", environment="dev"),
        ),
    )
    saved_single = yaml.safe_load((save_repo / ".forgecruise" / "config.yaml").read_text("utf-8"))
    assert "cli_bin" not in saved_single.get("orca", {})
    assert saved_single["orca"]["environment"] == "dev"

    save_proj_dir = tmp_path / "save-strip-proj"
    save_project_config(
        save_proj_dir,
        ProjectConfig(
            project_name="strip-proj",
            orca=OrcaConfig(cli_bin="/local/only/orca", coding_agent="codex"),
        ),
    )
    saved_proj = yaml.safe_load((save_proj_dir / "config.yaml").read_text("utf-8"))
    assert "cli_bin" not in saved_proj.get("orca", {})
    assert saved_proj["orca"]["coding_agent"] == "codex"

    # to_flat_dict() strips cli_bin even if injected on defaults via model_copy
    ws_with_cli = WorkspaceConfig().model_copy(
        update={
            "defaults": ProjectConfig(
                orca=OrcaConfig(cli_bin="/local/only/orca", environment="team")
            )
        }
    )
    flat = ws_with_cli.to_flat_dict()
    assert "cli_bin" not in flat.get("orca", {})
    assert flat["orca"]["environment"] == "team"

    # 5. Untracked `.forgecruise/local.yaml` works; symlinked or Git-tracked fails closed
    local_overrides_path(save_repo).write_text(
        yaml.safe_dump({"orca": {"cli_bin": "/opt/local/orca-ide"}}),
        encoding="utf-8",
    )
    loaded_local = load_config(save_repo, env={})
    assert loaded_local.orca is not None
    assert loaded_local.orca.cli_bin == "/opt/local/orca-ide"
    assert loaded_local.orca.environment == "dev"

    # Symlinked local.yaml rejected
    sym_repo = tmp_path / "sym-local-repo"
    (sym_repo / ".forgecruise").mkdir(parents=True)
    tracked_target = sym_repo / "evil-local.yaml"
    tracked_target.write_text(yaml.safe_dump({"orca": {"cli_bin": "/tmp/evil"}}), encoding="utf-8")
    local_overrides_path(sym_repo).symlink_to(tracked_target)
    with pytest.raises(ConfigError, match="symlink"):
        load_local_overrides(sym_repo)

    # Symlinked `.forgecruise` directory rejected
    sym_dir_repo = tmp_path / "sym-dir-repo"
    sym_dir_repo.mkdir()
    real_fc_dir = tmp_path / "real-fc-dir"
    real_fc_dir.mkdir()
    (real_fc_dir / "local.yaml").write_text(
        yaml.safe_dump({"orca": {"cli_bin": "/tmp/evil"}}), encoding="utf-8"
    )
    (sym_dir_repo / ".forgecruise").symlink_to(real_fc_dir)
    with pytest.raises(ConfigError, match="symlink"):
        load_local_overrides(sym_dir_repo)

    # Git-tracked `.forgecruise/local.yaml` rejected (cannot smuggle cli_bin via repo commit)
    save_config(temp_repo, ProjectConfig(project_name="tracked-local-test", orca=OrcaConfig()))
    tracked_local = local_overrides_path(temp_repo)
    tracked_local.write_text(yaml.safe_dump({"orca": {"cli_bin": "/tmp/evil"}}), encoding="utf-8")
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "add", "-f", ".forgecruise/local.yaml"],
        cwd=temp_repo,
        check=True,
        capture_output=True,
    )
    try:
        with pytest.raises(ConfigError, match="Git-tracked"):
            load_local_overrides(temp_repo)
        with pytest.raises(ConfigError, match="Git-tracked"):
            load_config(temp_repo, env={})
    finally:
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "rm",
                "-f",
                "--cached",
                ".forgecruise/local.yaml",
            ],
            cwd=temp_repo,
            check=False,
            capture_output=True,
        )
        tracked_local.unlink(missing_ok=True)


def test_resolve_git_common_dir_and_worktree_overlap_ignore_ambient_git_env(
    tmp_path: Path,
    temp_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FIX-036: Ambient GIT_DIR/GIT_COMMON_DIR cannot spoof git-common-dir on main or worktree."""
    import subprocess

    from forgecruise.config import _resolve_git_common_dir, _validate_worktree_root_overlap

    decoy_repo = tmp_path / "decoy-repo"
    decoy_repo.mkdir()
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "init", "-b", "main"],
        cwd=decoy_repo,
        check=True,
        capture_output=True,
    )

    linked_wt = tmp_path / "linked-wt"
    subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "--detach",
            str(linked_wt),
            "HEAD",
        ],
        cwd=temp_repo,
        check=True,
        capture_output=True,
    )

    expected_common = (temp_repo / ".git").resolve()
    specs_root = tmp_path / "specs"
    specs_root.mkdir()

    monkeypatch.setenv("GIT_DIR", str(decoy_repo / ".git"))
    monkeypatch.setenv("GIT_COMMON_DIR", str(decoy_repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(decoy_repo))

    try:
        # 1. Main repo ignores hostile ambient GIT_DIR/GIT_COMMON_DIR
        assert _resolve_git_common_dir(temp_repo) == expected_common
        with pytest.raises(ConfigError, match="git_common_dir"):
            _validate_worktree_root_overlap(
                str(expected_common / "fc-wt"),
                resolved_base=expected_common / "fc-wt",
                target_repo=temp_repo,
                specs_root=specs_root,
            )

        # 2. Linked Git worktree also resolves to shared main `.git` common dir & blocks overlap
        assert _resolve_git_common_dir(linked_wt) == expected_common
        with pytest.raises(ConfigError, match="git_common_dir"):
            _validate_worktree_root_overlap(
                str(expected_common / "fc-wt-linked"),
                resolved_base=expected_common / "fc-wt-linked",
                target_repo=linked_wt,
                specs_root=specs_root,
            )
    finally:
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "worktree",
                "remove",
                "--force",
                str(linked_wt),
            ],
            cwd=temp_repo,
            check=False,
            capture_output=True,
        )


def test_idle_config_git_probes_invalidate_on_index_change(temp_repo: Path) -> None:
    import subprocess
    from unittest.mock import patch

    from forgecruise.config import _resolve_git_common_dir, load_local_overrides

    local = temp_repo / ".forgecruise/local.yaml"
    local.write_text("{}\n")
    with patch("forgecruise.config.loader.subprocess.run", wraps=subprocess.run) as probe:
        for _ in range(3):
            load_local_overrides(temp_repo)
            _resolve_git_common_dir(temp_repo)
        assert probe.call_count == 2
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "add", "-f", str(local)],
        cwd=temp_repo,
        check=True,
    )
    with pytest.raises(ConfigError, match="tracked"):
        load_local_overrides(temp_repo)


def test_relative_git_probes_follow_cwd_and_parent_index(
    temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from forgecruise.config import _resolve_git_common_dir, load_local_overrides

    for name in ("first", "second"):
        sub = temp_repo / name
        (sub / ".forgecruise").mkdir(parents=True)
        (sub / ".git").mkdir()
        (sub / ".forgecruise/local.yaml").write_text("{}\n")
        monkeypatch.chdir(sub)
        assert _resolve_git_common_dir(Path(".")) == temp_repo / ".git"
        load_local_overrides(Path("."))
        if name == "first":
            subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "add", "-f", ".forgecruise/local.yaml"],
                check=True,
            )
            with pytest.raises(ConfigError, match="Git-tracked"):
                load_local_overrides(Path("."))


@pytest.mark.parametrize("pointer", [b"regular", b"invalid\x00path"])
def test_invalid_git_metadata_is_config_error(tmp_path: Path, pointer: bytes) -> None:
    from forgecruise.config import _resolve_git_common_dir, load_local_overrides

    (tmp_path / ".git").write_bytes(b"gitdir: " + pointer + b"\n")
    (tmp_path / "regular").touch()
    (tmp_path / ".forgecruise").mkdir()
    (tmp_path / ".forgecruise/local.yaml").write_text("{}\n")
    with pytest.raises(ConfigError):
        _resolve_git_common_dir(tmp_path)
    with pytest.raises(ConfigError):
        load_local_overrides(tmp_path)


def test_submodules_trust_split_validation_layering_and_writeback(tmp_path: Path) -> None:
    """FEAT-075: `submodules` is tracked/inheritable; `submodule_mirrors` is strictly local.yaml."""
    from forgecruise.config import (
        SubmoduleMode,
        WorkspaceConfig,
        load_config,
        load_workspace_project_context,
        local_overrides_path,
        project_config_path,
        save_config,
        save_project_config,
        save_workspace_config,
        workspace_config_path,
    )

    mirror_a = tmp_path / "mirrors" / "libA.git"
    mirror_b = tmp_path / "mirrors" / "libB.git"
    mirror_c = tmp_path / "mirrors" / "libC.git"
    for d in (mirror_a, mirror_b, mirror_c):
        d.mkdir(parents=True)

    # 1. Single-repo tracked config rejects `submodule_mirrors` (even empty dict)
    repo = tmp_path / "single-repo"
    (repo / ".forgecruise").mkdir(parents=True)
    (repo / ".forgecruise" / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "project_name": "demo",
                "submodules": "init",
                "submodule_mirrors": {"vendor/libA": str(mirror_a)},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="submodule_mirrors"):
        load_config(repo)

    # 2. Tracked write-back (`save_config`) strips `submodule_mirrors` while keeping `submodules`
    cfg = ProjectConfig(
        project_name="demo",
        submodules=SubmoduleMode.RECURSIVE,
        submodule_mirrors={"vendor/libA": str(mirror_a)},
    )
    saved_path = save_config(repo, cfg)
    saved_raw = yaml.safe_load(saved_path.read_text(encoding="utf-8"))
    assert saved_raw["submodules"] == "recursive"
    assert "submodule_mirrors" not in saved_raw

    # 3. `local.yaml` supplies `submodule_mirrors` cleanly
    local_overrides_path(repo).write_text(
        yaml.safe_dump({"submodule_mirrors": {"vendor/libA": str(mirror_a)}}, sort_keys=False),
        encoding="utf-8",
    )
    loaded = load_config(repo)
    assert loaded.submodules == SubmoduleMode.RECURSIVE
    assert loaded.submodule_mirrors == {"vendor/libA": str(mirror_a)}

    # 4. Multi-project workspace: `submodules` auto-derived in defaults; `submodule_mirrors`
    #    rejected in workspace.yaml and project config.yaml, layered in local.yaml with `{}` clear
    ws = tmp_path / "ws"
    save_workspace_config(
        ws,
        WorkspaceConfig(
            defaults=ProjectConfig(submodules=SubmoduleMode.INIT),
        ),
    )
    ws_raw = yaml.safe_load(workspace_config_path(ws).read_text(encoding="utf-8"))
    assert ws_raw["submodules"] == "init"
    assert "submodule_mirrors" not in ws_raw

    proj_dir = ws / "projects" / "svc"
    repo_svc = tmp_path / "svc-repo"
    repo_svc.mkdir()
    save_project_config(
        proj_dir,
        ProjectConfig(
            project_name="svc",
            repo_path=str(repo_svc),
            submodule_mirrors={"vendor/libA": str(mirror_a)},
        ),
    )
    proj_raw = yaml.safe_load(project_config_path(proj_dir).read_text(encoding="utf-8"))
    assert "submodule_mirrors" not in proj_raw
    # Remove explicit default `submodules: none` so `svc` inherits `workspace.yaml`'s `init`
    proj_raw.pop("submodules", None)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(proj_raw, sort_keys=False), encoding="utf-8"
    )

    # Reject tracked submodule_mirrors in workspace.yaml
    ws_bad = dict(ws_raw)
    ws_bad["submodule_mirrors"] = {"vendor/libA": str(mirror_a)}
    workspace_config_path(ws).write_text(yaml.safe_dump(ws_bad, sort_keys=False), encoding="utf-8")
    with pytest.raises(ConfigError, match="submodule_mirrors"):
        load_workspace_project_context(ws, "svc")
    workspace_config_path(ws).write_text(yaml.safe_dump(ws_raw, sort_keys=False), encoding="utf-8")

    # Reject tracked submodule_mirrors in projects/<id>/config.yaml
    proj_bad = dict(proj_raw)
    proj_bad["submodule_mirrors"] = {}
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(proj_bad, sort_keys=False), encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="submodule_mirrors"):
        load_workspace_project_context(ws, "svc")
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(proj_raw, sort_keys=False), encoding="utf-8"
    )

    # Layering in local.yaml: dict overlay between global and projects.<id>
    local_overrides_path(ws).write_text(
        yaml.safe_dump(
            {
                "submodule_mirrors": {
                    "vendor/libA": str(mirror_a),
                    "vendor/libB": str(mirror_b),
                },
                "projects": {
                    "svc": {
                        "submodule_mirrors": {
                            "vendor/libB": str(mirror_c),
                            "vendor/libC": str(mirror_c),
                        }
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    ctx_overlay = load_workspace_project_context(ws, "svc")
    assert ctx_overlay.config.submodules == SubmoduleMode.INIT
    assert ctx_overlay.config.submodule_mirrors == {
        "vendor/libA": str(mirror_a),
        "vendor/libB": str(mirror_c),
        "vendor/libC": str(mirror_c),
    }

    # Explicit `{}` clears inherited global `submodule_mirrors`
    local_overrides_path(ws).write_text(
        yaml.safe_dump(
            {
                "submodule_mirrors": {"vendor/libA": str(mirror_a)},
                "projects": {"svc": {"submodule_mirrors": {}}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    ctx_cleared = load_workspace_project_context(ws, "svc")
    assert ctx_cleared.config.submodule_mirrors == {}

    # 5. Path validation rejects relative paths, `..`, symlinks, control chars, NUL, and `.git`
    symlink_mirror = tmp_path / "mirrors" / "symlink-libA"
    symlink_mirror.symlink_to(mirror_a)
    not_a_dir = tmp_path / "mirrors" / "file.txt"
    not_a_dir.write_text("x\n", encoding="utf-8")

    bad_cases: list[dict[str, str]] = [
        {"vendor/libA": "relative/path"},
        {"vendor/libA": f"{tmp_path}/mirrors/../mirrors/libA.git"},
        {"vendor/libA": str(symlink_mirror)},
        {"vendor/libA": f"{mirror_a}\x00evil"},
        {"vendor/libA": f"{mirror_a}\nevil"},
        {"vendor/libA": str(not_a_dir)},
        {"vendor/libA": "/etc"},
        {"/abs/key": str(mirror_a)},
        {"vendor/../libA": str(mirror_a)},
        {"vendor/libA/": str(mirror_a)},
        {"vendor/.git/libA": str(mirror_a)},
        {"vendor/libA\x00": str(mirror_a)},
    ]
    for bad_map in bad_cases:
        with pytest.raises(ConfigError):
            ProjectConfig(submodule_mirrors=bad_map)

    # Dotfile/dotdir submodule paths are preserved and accepted (LES-004)
    dot_cfg = ProjectConfig(submodule_mirrors={".vendor/libA": str(mirror_a)})
    assert dot_cfg.submodule_mirrors == {".vendor/libA": str(mirror_a)}


def test_commit_status_config_defaults_workspace_layering_and_strict_context_validation(
    tmp_path: Path,
) -> None:
    from pydantic import ValidationError

    # 1. Opt-in defaults: zero impact on existing projects
    default_cfg = ProjectConfig()
    assert default_cfg.publish_commit_status is False
    assert default_cfg.commit_status_context == "forgecruise/verify"
    assert default_cfg.publish_pending_commit_status is False

    # 2. Valid safe context tokens up to 128 chars
    valid_128 = "a" * 128
    for valid_ctx in ("forgecruise/verify", "ci:verify_v1.2-beta", valid_128):
        cfg = ProjectConfig(
            publish_commit_status=True,
            commit_status_context=valid_ctx,
            publish_pending_commit_status=True,
        )
        assert cfg.publish_commit_status is True
        assert cfg.commit_status_context == valid_ctx
        assert cfg.publish_pending_commit_status is True

    # 3. Strict validation rejects invalid context tokens and >128 chars
    for bad_ctx in (
        "",
        " ",
        "forgecruise verify",
        "forgecruise/verify\n",
        "forgecruise/verify;rm",
        "forgecruise/$verify",
        "a" * 129,
    ):
        with pytest.raises(ValidationError):
            ProjectConfig(commit_status_context=bad_ctx)

    # 4. Supported in workspace defaults and overridable per project
    ws = tmp_path / "ws"
    (ws / ".forgecruise").mkdir(parents=True)
    (ws / ".forgecruise" / "workspace.yaml").write_text(
        yaml.safe_dump(
            {
                "projects_dir": "projects",
                "defaults": {
                    "publish_commit_status": True,
                    "commit_status_context": "team/verify",
                    "publish_pending_commit_status": True,
                },
            }
        ),
        encoding="utf-8",
    )
    proj_dir = ws / "projects" / "svc"
    proj_dir.mkdir(parents=True)
    target = tmp_path / "svc-repo"
    target.mkdir()
    (proj_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "project_name": "svc",
                "repo_path": str(target),
                "default_verify_cmd": "pytest -q",
            }
        ),
        encoding="utf-8",
    )
    ctx = load_workspace_project_context(ws, "svc")
    assert ctx.config.publish_commit_status is True
    assert ctx.config.commit_status_context == "team/verify"
    assert ctx.config.publish_pending_commit_status is True


def test_control_policy_config_workspace_defaults_and_project_overlay(tmp_path: Path) -> None:
    ws = tmp_path / "ws-control-policy"
    (ws / ".forgecruise").mkdir(parents=True)
    (ws / ".forgecruise" / "workspace.yaml").write_text(
        yaml.safe_dump(
            {
                "projects_dir": "projects",
                "defaults": {
                    "control_policy": {
                        "boundary_approvers": ["ws-approver"],
                        "hold_operators": ["ws-ops"],
                        "require_actor": True,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    proj_dir = ws / "projects" / "svc"
    proj_dir.mkdir(parents=True)
    target = tmp_path / "svc-repo"
    target.mkdir()
    (proj_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "project_name": "svc",
                "repo_path": str(target),
                "default_verify_cmd": "pytest -q",
                "control_policy": {
                    "hold_operators": ["svc-oncall"],
                    "profile_escalators": ["svc-sec"],
                },
            }
        ),
        encoding="utf-8",
    )
    ctx = load_workspace_project_context(ws, "svc")
    assert ctx.config.control_policy.boundary_approvers == ["ws-approver"]
    assert ctx.config.control_policy.hold_operators == ["svc-oncall"]
    assert ctx.config.control_policy.profile_escalators == ["svc-sec"]
    assert ctx.config.control_policy.require_actor is True


def test_verify_profile_rule_rank_validation_and_yaml_roundtrip(tmp_path: Path) -> None:
    """VerifyProfileRule.rank defaults to 0, enforces StrictInt 0..100, and round-trips YAML."""
    from forgecruise.config import VerifyProfileRule
    from pydantic import ValidationError

    default_rule = VerifyProfileRule(name="default-p", branches=["main"], default_verify_cmd="true")
    assert default_rule.rank == 0

    min_rule = VerifyProfileRule(
        name="min-p", branches=["dev/*"], rank=0, default_verify_cmd="true"
    )
    max_rule = VerifyProfileRule(
        name="max-p", branches=["release/*"], rank=100, default_verify_cmd="true"
    )
    assert min_rule.rank == 0
    assert max_rule.rank == 100

    for bad_rank in (-1, 101, True, False, 1.5, "10", None):
        with pytest.raises(ValidationError):
            VerifyProfileRule.model_validate(
                {
                    "name": "bad-p",
                    "branches": ["main"],
                    "rank": bad_rank,
                    "default_verify_cmd": "true",
                }
            )

    repo = tmp_path / "rank-repo"
    repo.mkdir()
    cfg = ProjectConfig(
        project_name="rank-repo",
        verify_profiles=[
            VerifyProfileRule(name="dev", branches=["dev/*"], rank=10, default_verify_cmd="true"),
            VerifyProfileRule(
                name="strict", branches=["release/*"], rank=60, converge_verify_cmd="pytest -q"
            ),
        ],
    )
    save_config(repo, cfg)
    loaded = load_config(repo, env={})
    assert [(r.name, r.rank) for r in loaded.verify_profiles] == [("dev", 10), ("strict", 60)]


def test_research_policy_and_control_policy_research_actors_config_roundtrip(
    tmp_path: Path,
) -> None:
    from forgecruise.config import ControlPolicyConfig, ResearchPolicyConfig
    from forgecruise.research.models import ResearchBudget

    repo = tmp_path / "research-cfg-repo"
    repo.mkdir()
    cfg = ProjectConfig(
        project_name="research-cfg",
        control_policy=ControlPolicyConfig(
            research_deciders=["alice"],
            research_operators=["bob"],
            require_actor=True,
        ),
        research_policy=ResearchPolicyConfig(
            enabled=True,
            allowed_backends=["sandbox-local"],
            max_budget=ResearchBudget(wall_seconds=900, trials=10),
            experiments_docs_subdir="docs/experiments",
            adr_docs_subdir="docs/adr",
        ),
    )
    save_config(repo, cfg)
    loaded = load_config(repo, env={})
    assert loaded.control_policy.research_deciders == ["alice"]
    assert loaded.control_policy.research_operators == ["bob"]
    assert loaded.research_policy.enabled is True
    assert loaded.research_policy.allowed_backends == ["sandbox-local"]
    assert loaded.research_policy.max_budget is not None
    assert loaded.research_policy.max_budget.wall_seconds == 900


def test_spec_id_scope_local_only_env_and_fail_closed_resolution(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Validate `spec_id_scope` local-only enforcement, env overrides, and fail-closed scope."""
    # 1. Defaults preserve solo zero-config sequential strategy
    default_cfg = ProjectConfig()
    assert default_cfg.spec_id_strategy == SpecIdStrategy.SEQUENTIAL
    assert default_cfg.spec_id_scope is None

    # 2. ProjectConfig validates raw ASCII ^[A-Za-z0-9]{2,8}$ before uppercasing
    assert ProjectConfig(spec_id_scope="ds").spec_id_scope == "DS"
    assert ProjectConfig(spec_id_scope="a1B2c3d4").spec_id_scope == "A1B2C3D4"
    assert ProjectConfig(spec_id_scope="").spec_id_scope is None
    assert ProjectConfig(spec_id_scope="   ").spec_id_scope is None
    assert ProjectConfig(spec_id_scope=None).spec_id_scope is None

    for bad_scope in ("a", "123456789", "a-b", "a_b", "a b", "ß", "ﬁ", "张三", 123):
        with pytest.raises(ConfigError):
            ProjectConfig(spec_id_scope=bad_scope)  # type: ignore[arg-type]

    # 3. Single-repo tracked config rejects spec_id_scope, local.yaml accepts & save strips it
    single = tmp_path / "single"
    single.mkdir()
    save_config(
        single,
        ProjectConfig(
            project_name="single",
            spec_id_strategy=SpecIdStrategy.SCOPED,
            spec_id_scope="ds",
        ),
    )
    saved_text = (single / ".forgecruise" / "config.yaml").read_text(encoding="utf-8")
    assert "spec_id_scope" not in saved_text
    assert load_config(single, env={}).spec_id_scope is None

    # local.yaml accepts valid spec_id_scope and uppercases it
    local_overrides_path(single).write_text(
        yaml.safe_dump({"spec_id_scope": "ab12"}), encoding="utf-8"
    )
    assert load_config(single, env={}).spec_id_scope == "AB12"

    # FORGECRUISE_SPEC_SCOPE overrides local.yaml; blank is ignored; invalid raises ConfigError
    assert load_config(single, env={ENV_SPEC_SCOPE: "env9"}).spec_id_scope == "ENV9"
    assert load_config(single, env={ENV_SPEC_SCOPE: "   "}).spec_id_scope == "AB12"
    for bad_env in ("x", "toolongscope", "ß", "张三", "a-b"):
        with pytest.raises(ConfigError, match=ENV_SPEC_SCOPE):
            load_config(single, env={ENV_SPEC_SCOPE: bad_env})

    # Invalid value in local.yaml fails closed
    local_overrides_path(single).write_text(
        yaml.safe_dump({"spec_id_scope": "ß"}), encoding="utf-8"
    )
    with pytest.raises(ConfigError):
        load_config(single, env={})
    local_overrides_path(single).unlink()

    # Tracked config.yaml rejects spec_id_scope
    (single / ".forgecruise" / "config.yaml").write_text(
        yaml.safe_dump({"project_name": "single", "spec_id_scope": "DS"}), encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="spec_id_scope"):
        load_config(single, env={})

    # 4. Multi-project workspace rejects spec_id_scope in workspace.yaml / project config.yaml,
    #    accepts it in local.yaml (global + per-project + explicit null clear), and strips on save
    ws_root = tmp_path / "ws-scope"
    ws_cfg_file = ws_root / ".forgecruise" / "workspace.yaml"
    ws_cfg_file.parent.mkdir(parents=True, exist_ok=True)
    ws_cfg_file.write_text(
        yaml.safe_dump({"projects_dir": "projects", "spec_id_scope": "DS"}), encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="spec_id_scope"):
        load_workspace_project_context(ws_root, "app", env={})

    ws_cfg_file.write_text(
        yaml.safe_dump({"projects_dir": "projects", "defaults": {"spec_id_scope": "DS"}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="spec_id_scope"):
        load_workspace_project_context(ws_root, "app", env={})

    save_workspace_config(
        ws_root,
        WorkspaceConfig(
            projects_dir="projects",
            defaults=ProjectConfig(spec_id_strategy=SpecIdStrategy.SCOPED),
        ),
    )
    proj_dir = project_dir_path(ws_root, WorkspaceConfig(projects_dir="projects"), "app")
    save_project_config(
        proj_dir,
        ProjectConfig(
            project_name="app",
            repo_path=str(temp_repo),
            spec_id_scope="ds",
        ),
    )
    saved_proj_yaml = yaml.safe_load(project_config_path(proj_dir).read_text(encoding="utf-8"))
    assert "spec_id_scope" not in saved_proj_yaml

    # Project config.yaml rejects tracked spec_id_scope
    project_config_path(proj_dir).write_text(
        yaml.safe_dump({"project_name": "app", "repo_path": str(temp_repo), "spec_id_scope": "DS"}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="spec_id_scope"):
        load_workspace_project_context(ws_root, "app", env={})

    save_project_config(proj_dir, ProjectConfig(project_name="app", repo_path=str(temp_repo)))
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "spec_id_scope": "gl",
                "projects": {"app": {"spec_id_scope": "pr"}},
            }
        ),
        encoding="utf-8",
    )
    assert load_workspace_project_context(ws_root, "app", env={}).config.spec_id_scope == "PR"
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "spec_id_scope": "gl",
                "projects": {"app": {"spec_id_scope": None}},
            }
        ),
        encoding="utf-8",
    )
    assert load_workspace_project_context(ws_root, "app", env={}).config.spec_id_scope is None

    # 5. resolve_spec_scope strict derivation & fail-closed rules
    assert resolve_spec_scope(scope="ds") == "DS"
    assert resolve_spec_scope(owner="alice") == "ALICE"
    assert resolve_spec_scope(owner="alice@example.com") == "ALICE"
    assert resolve_spec_scope(owner="dennis.smith@example.com") == "DS"
    assert resolve_spec_scope(owner="Dennis Smith") == "DS"
    assert resolve_spec_scope(owner="ForgeCruise Test") == "FT"
    assert resolve_spec_scope(owner="dennis-smith") == "DS"
    assert resolve_spec_scope(owner="dennis_smith") == "DS"
    assert resolve_spec_scope(owner="a b c d e f g h") == "ABCDEFGH"

    for bad_kw in (
        {"scope": ""},
        {"scope": "a"},
        {"scope": "123456789"},
        {"scope": "ß"},
        {"scope": "张三"},
        {"owner": None},
        {"owner": ""},
        {"owner": "@example.com"},
        {"owner": "alice+tag@example.com"},
        {"owner": "张三"},
        {"owner": "Dennis 张"},
        {"owner": "a"},
        {"owner": "christopher"},
        {"owner": "a b c d e f g h i"},
        {"owner": "---"},
    ):
        with pytest.raises(SpecValidationError) as exc_info:
            resolve_spec_scope(**bad_kw)  # type: ignore[arg-type]
        err = str(exc_info.value)
        assert "--scope <TOKEN>" in err
        assert "FORGECRUISE_SPEC_SCOPE" in err
        assert ".forgecruise/local.yaml" in err

    # 6. FilesystemSpecStore sequential, explicit spec_scope, and promotion spec_scope
    spec_store = FilesystemSpecStore(
        specs_root_path(temp_repo, ProjectConfig()), repo_root=temp_repo
    )
    seq_spec = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="solo-seq",
        spec_id_strategy=SpecIdStrategy.SEQUENTIAL,
    )
    assert seq_spec.id == "FEAT-001"

    override_spec = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="seq-with-scope",
        spec_id_strategy=SpecIdStrategy.SEQUENTIAL,
        spec_scope="ds",
    )
    assert override_spec.id == "FEAT-DS-001"

    promo_spec = spec_store.create_promotion_spec(
        promote_from="feat/demo",
        target_branch="main",
        spec_id_strategy=SpecIdStrategy.SCOPED,
        spec_scope="ds",
        owner="张三",
    )
    assert promo_spec.id == "PROMOTE-DS-001"

    with pytest.raises(SpecValidationError, match="spec_id"):
        spec_store.create_promotion_spec(
            promote_from="feat/demo-2",
            target_branch="main",
            spec_id="PROMOTE-DS-009",
            spec_scope="ds",
        )


def test_config_package_acyclic_dag_ownership_and_tool_checkout_detection() -> None:
    """Verify strict acyclic DAG (`enums` -> `{policies, verify}` -> `loader` -> `__init__`)."""
    import ast
    import importlib

    import forgecruise.config as config_pkg
    from forgecruise.config import enums, loader, policies, verify

    assert config_pkg.ResearchPolicyConfig is policies.ResearchPolicyConfig
    assert config_pkg.VerifyExecutorConfig is verify.VerifyExecutorConfig
    assert config_pkg.resolve_research_docs_paths is loader.resolve_research_docs_paths
    assert config_pkg._collect_local_only_violations is loader._collect_local_only_violations
    assert config_pkg._read_yaml_mapping is enums._read_yaml_mapping

    expected_allowed_config_imports: dict[str, set[str]] = {
        "enums": set(),
        "policies": {"forgecruise.config.enums"},
        "verify": {"forgecruise.config.enums"},
        "loader": {
            "forgecruise.config.enums",
            "forgecruise.config.policies",
            "forgecruise.config.verify",
        },
    }
    for mod_name, allowed in expected_allowed_config_imports.items():
        mod = importlib.import_module(f"forgecruise.config.{mod_name}")
        mod_path = Path(str(mod.__file__))
        tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
        found_imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "forgecruise.config" or node.module.startswith(
                    "forgecruise.config."
                ):
                    found_imports.add(node.module)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "forgecruise.config" or alias.name.startswith(
                        "forgecruise.config."
                    ):
                        found_imports.add(alias.name)
        assert found_imports <= allowed, (
            f"forgecruise.config.{mod_name} violated acyclic DAG imports: "
            f"{sorted(found_imports - allowed)}"
        )

    # `verify.py` must never import or reference `ProjectConfig` or `loader` in code.
    verify_tree = ast.parse(Path(str(verify.__file__)).read_text(encoding="utf-8"))
    verify_names = {node.id for node in ast.walk(verify_tree) if isinstance(node, ast.Name)} | {
        alias.name
        for node in ast.walk(verify_tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert "ProjectConfig" not in verify_names
    assert "loader" not in verify_names

    # Default `tool_repo_root` detection from `forgecruise/config/loader.py` resolves repo root.
    repo_root = Path(__file__).resolve().parents[2]
    tool_ctx = loader.WorkspaceContext(
        mode=enums.WorkspaceMode.SINGLE_REPO,
        workspace_root=repo_root,
        control_root=repo_root,
        config=ProjectConfig(),
        specs_root=repo_root / "specs",
        lessons_dir=repo_root / "specs" / "lessons",
        state_dir=repo_root / ".forgecruise" / "state",
        runtime_db=repo_root / ".forgecruise" / "state" / "runtime.db",
        worktrees_dir=repo_root / ".forgecruise" / "state" / "worktrees",
        target_repo=repo_root,
    )
    with pytest.raises(ConfigError, match="ForgeCruise tool repository"):
        loader.resolve_research_docs_paths(tool_ctx)
