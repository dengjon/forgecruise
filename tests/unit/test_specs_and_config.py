"""Unit tests for config, unified Spec contracts, protocol invariants, and SQLite WAL store."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

import pytest
from forgecruise.config import (
    ENV_ANTIGRAVITY_MODEL,
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    ENV_HOST,
    ENV_RUNNER,
    ConfigError,
    GitHubAppConfig,
    HostKind,
    ProjectConfig,
    RunnerKind,
    load_config,
    runtime_db_path,
    save_config,
    specs_root_path,
)
from forgecruise.models import (
    FindingSeverity,
    NeedsHumanGate,
    ReviewFinding,
    ReviewRequest,
    RunPhase,
    RunRecord,
    SpecKind,
    SpecStatus,
    StepKind,
    StepStatus,
    TimelineStep,
)
from forgecruise.ports import AgentRunner
from forgecruise.specs import (
    FilesystemSpecStore,
    SpecNotFoundError,
    SpecValidationError,
    parse_spec_markdown,
    render_spec_markdown,
)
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

        spec_store.set_status(base_spec.id, SpecStatus.NEEDS_HUMAN)
        views = reopened.build_spec_views(spec_store.list_specs())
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
            app_id=6325411,
            installation_id=195584585,
            private_key_path="~/.config/forgecruise/bot.pem",
            bot_name="forgecruise-bot[bot]",
            bot_email="371818606+forgecruise-bot[bot]@users.noreply.github.com",
        ),
    )
    save_config(tmp_path, cfg)
    reloaded = load_config(tmp_path)
    assert reloaded.runner == RunnerKind.ANTIGRAVITY
    assert reloaded.host == HostKind.GITHUB
    assert reloaded.github_app is not None
    assert reloaded.github_app.app_id == 6325411
    assert reloaded.github_app.installation_id == 195584585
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
            ENV_ANTIGRAVITY_MODEL: "gemini-2.5-pro",
        },
    )
    assert overridden.runner == RunnerKind.CODEX
    assert overridden.host == HostKind.LOCAL
    assert overridden.antigravity_model == "gemini-2.5-pro"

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
        load_config(tmp_path, env={ENV_HOST: "gitlab"})


def test_github_app_key_source_status_precedence(tmp_path: Path) -> None:
    missing_file = tmp_path / "missing.pem"
    existing_file = tmp_path / "existing.pem"
    existing_file.write_text("placeholder", encoding="utf-8")

    app_cfg = GitHubAppConfig(
        app_id=6325411,
        installation_id=195584585,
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
