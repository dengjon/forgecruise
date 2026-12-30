"""Focused unit tests for FEAT-077 opt-in commit-status publication & pending isolation."""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from forgecruise.config import (
    HostAuthConfig,
    HostKind,
    ProjectConfig,
    VerifyProfileRule,
    WorkspaceContext,
    WorkspaceMode,
    load_config,
)
from forgecruise.engine._convergence_ops import (
    ConvergenceConfig,
    execute_fast_verify,
    execute_verify_and_ci,
)
from forgecruise.engine._helpers import (
    COMMIT_STATUS_DESCRIPTION_MAX_CHARS,
    format_commit_status_description,
)
from forgecruise.engine._merge_trial import run_trial_merge_verify
from forgecruise.engine.workflow import WorkflowEngine
from forgecruise.factory import build_host
from forgecruise.hosts.bitbucket import (
    BitbucketAdapter,
    BitbucketCloudAdapter,
    BitbucketServerAdapter,
)
from forgecruise.hosts.github import GitHubCLIAdapter
from forgecruise.hosts.gitlab import GitLabAdapter
from forgecruise.hosts.local import LocalGitAdapter, LocalPrStore, rollup_local_checks
from forgecruise.models import (
    CheckStatus,
    HandoffStage,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    RunStage,
    SpecKind,
)
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox


def _make_workspace_ctx(tmp_path: Path, cfg: ProjectConfig) -> WorkspaceContext:
    state_dir = tmp_path / ".forgecruise" / "state"
    return WorkspaceContext(
        mode=WorkspaceMode.SINGLE_REPO,
        workspace_root=tmp_path,
        control_root=tmp_path,
        config=cfg,
        specs_root=tmp_path / "specs",
        lessons_dir=tmp_path / "specs" / "lessons",
        state_dir=state_dir,
        runtime_db=state_dir / "runtime.db",
        worktrees_dir=state_dir / "worktrees",
        target_repo=tmp_path,
    )


def test_format_commit_status_description_metadata_first_and_redacted() -> None:
    secret = "ghp_" + ("1234567890abcdef" * 2) + "1234"
    long_detail = (
        f"Local verification passed with token {secret} and url "
        f"https://bot:supersecret@example.com/repo " + ("x" * 240)
    )
    desc = format_commit_status_description(
        target_branch="release/2026.12",
        target_sha="abcdef1234567890abcdef1234567890abcdef12",
        profile_name="release-full",
        detail=long_detail,
    )
    assert len(desc) <= COMMIT_STATUS_DESCRIPTION_MAX_CHARS
    assert desc.startswith("target=release/2026.12 base=abcdef123456 profile=release-full | ")
    assert secret not in desc
    assert "supersecret" not in desc
    assert "[REDACTED]" in desc
    assert "\n" not in desc


def test_build_host_passes_ignored_pending_contexts_strictly_when_enabled(tmp_path: Path) -> None:
    store = RuntimeStore(tmp_path / "runtime.db")
    try:
        for host_kind, host_auth in (
            (HostKind.LOCAL, None),
            (HostKind.GITHUB, None),
            (HostKind.GITLAB, HostAuthConfig(provider="gitlab", token_env="GL_TOKEN")),
            (
                HostKind.BITBUCKET,
                HostAuthConfig(
                    provider="bitbucket",
                    flavor="server",
                    api_base_url="https://bb.example.com",
                    project_key="ENG",
                    repo_slug="app",
                    token_env="BB_TOKEN",
                ),
            ),
            (
                HostKind.BITBUCKET,
                HostAuthConfig(
                    provider="bitbucket",
                    flavor="cloud",
                    namespace="ws",
                    repo_slug="app",
                    token_env="BB_TOKEN",
                ),
            ),
        ):
            cfg_off = ProjectConfig(
                host=host_kind,
                host_auth=host_auth,
                publish_commit_status=False,
                commit_status_context="custom/verify",
            )
            host_off = build_host(_make_workspace_ctx(tmp_path, cfg_off), store)
            target_off = host_off.delegate if isinstance(host_off, BitbucketAdapter) else host_off
            assert isinstance(
                target_off,
                (
                    LocalGitAdapter,
                    GitHubCLIAdapter,
                    GitLabAdapter,
                    BitbucketServerAdapter,
                    BitbucketCloudAdapter,
                ),
            )
            assert target_off.ignored_pending_status_contexts == frozenset()
            if isinstance(host_off, LocalGitAdapter):
                host_off.close()

            cfg_on = cfg_off.model_copy(update={"publish_commit_status": True})
            host_on = build_host(_make_workspace_ctx(tmp_path, cfg_on), store)
            target_on = host_on.delegate if isinstance(host_on, BitbucketAdapter) else host_on
            assert target_on.ignored_pending_status_contexts == frozenset({"custom/verify"})
            if isinstance(host_on, LocalGitAdapter):
                host_on.close()
    finally:
        store.close()


def test_rollup_local_checks_merges_pr_and_commit_statuses_with_exact_pending_isolation(
    temp_repo: Path,
) -> None:
    store = LocalPrStore(temp_repo / ".forgecruise" / "state" / "local_host.db")
    try:
        pr_passed = PullRequestInfo(
            number=1,
            url="local://pr/1",
            branch_name="fc/FIX-001-demo",
            target_branch="main",
            head_sha="a" * 40,
            state=PullRequestState.OPEN,
            checks_status=CheckStatus.PASSED,
            checks_summary="Local checks clean",
        )
        # 1. Self-context pending alone -> ignored, preserves PASSED
        st, summary = rollup_local_checks(
            pr_passed,
            [{"context": "forgecruise/verify", "state": "pending"}],
            ignored_pending_status_contexts=("forgecruise/verify",),
        )
        assert st == CheckStatus.PASSED
        assert summary == "Local checks clean"

        from forgecruise.hosts.bitbucket_server import rollup_bitbucket_build_statuses
        from forgecruise.hosts.github import _rollup_checks
        from forgecruise.hosts.gitlab import _rollup_gitlab_checks

        own = "forgecruise/verify"
        external = own + " "
        for result, _ in (
            _rollup_checks(
                [{"state": "PENDING", "context": external}], ignored_pending_status_contexts=(own,)
            ),
            rollup_bitbucket_build_statuses(
                [{"state": "INPROGRESS", "key": external}], ignored_pending_status_contexts=(own,)
            ),
            _rollup_gitlab_checks(
                None,
                [{"status": "pending", "name": external}, {"status": "pending", "name": own}],
                ignored_pending_status_contexts=(own,),
            ),
            rollup_local_checks(
                pr_passed,
                [{"state": "pending", "context": external}],
                ignored_pending_status_contexts=(own,),
            ),
        ):
            assert result == CheckStatus.PENDING

        # 2. Self-context pending without opt-in -> blocks as PENDING
        st_unignored, _ = rollup_local_checks(
            pr_passed,
            [{"context": "forgecruise/verify", "state": "pending"}],
            ignored_pending_status_contexts=(),
        )
        assert st_unignored == CheckStatus.PENDING

        # 3. Self-context failure / unknown state -> NEVER ignored
        st_fail, summary_fail = rollup_local_checks(
            pr_passed,
            [{"context": "forgecruise/verify", "state": "failure"}],
            ignored_pending_status_contexts=("forgecruise/verify",),
        )
        assert st_fail == CheckStatus.FAILED
        assert "forgecruise/verify" in summary_fail

        st_unknown, _ = rollup_local_checks(
            pr_passed,
            [{"context": "forgecruise/verify", "state": "mystery_state"}],
            ignored_pending_status_contexts=("forgecruise/verify",),
        )
        assert st_unknown == CheckStatus.PENDING

        # 4. External CI pending -> NEVER ignored
        st_ext, summary_ext = rollup_local_checks(
            pr_passed,
            [
                {"context": "forgecruise/verify", "state": "pending"},
                {"context": "ci/external", "state": "pending"},
            ],
            ignored_pending_status_contexts=("forgecruise/verify",),
        )
        assert st_ext == CheckStatus.PENDING
        assert "ci/external" in summary_ext

        # 5. PR-level PENDING / FAILED is always preserved even when commit statuses are green
        pr_pending = pr_passed.model_copy(
            update={"checks_status": CheckStatus.PENDING, "checks_summary": "PR CI running"}
        )
        st_pr_pending, summary_pr_pending = rollup_local_checks(
            pr_pending,
            [{"context": "forgecruise/verify", "state": "success"}],
            ignored_pending_status_contexts=("forgecruise/verify",),
        )
        assert st_pr_pending == CheckStatus.PENDING
        assert "PR CI running" in summary_pr_pending

        pr_failed = pr_passed.model_copy(
            update={"checks_status": CheckStatus.FAILED, "checks_summary": "PR CI red"}
        )
        st_pr_failed, summary_pr_failed = rollup_local_checks(
            pr_failed,
            [{"context": "forgecruise/verify", "state": "success"}],
            ignored_pending_status_contexts=("forgecruise/verify",),
        )
        assert st_pr_failed == CheckStatus.FAILED
        assert "PR CI red" in summary_pr_failed

        # 6. LocalGitAdapter hydrates PRs & get_failed_checks_log from local_commit_statuses
        adapter = LocalGitAdapter(
            temp_repo,
            store,
            ignored_pending_status_contexts=("forgecruise/verify",),
        )
        spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="local-status",
            title="Local status check",
            target_branch="main",
            allowed_paths=["app/"],
        )
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=temp_repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        adapter.ensure_branch(branch_name="fc/FIX-001-local-status", base_branch="main")
        pr = adapter.ensure_pull_request(
            spec=spec,
            branch_name="fc/FIX-001-local-status",
            target_branch="main",
            head_sha=head_sha,
            body="body",
        )
        adapter.set_commit_status(head_sha, "pending", "forgecruise/verify", "running")
        fetched = adapter.get_pull_request(branch_name=pr.branch_name, pr_number=pr.number)
        assert fetched is not None and fetched.checks_status == CheckStatus.PASSED

        adapter.set_commit_status(head_sha, "failure", "forgecruise/verify", "pytest exit 1")
        fetched_fail = adapter.get_pull_request(branch_name=pr.branch_name, pr_number=pr.number)
        assert fetched_fail is not None and fetched_fail.checks_status == CheckStatus.FAILED
        log = adapter.get_failed_checks_log(pr_number=pr.number, head_sha=head_sha)
        assert "forgecruise/verify" in log and "pytest exit 1" in log
    finally:
        store.close()


def test_safe_publish_commit_status_opt_in_non_fatal_and_serialized(
    temp_repo: Path, runtime_store: RuntimeStore, caplog: Any
) -> None:
    cfg = load_config(temp_repo).model_copy(
        update={
            "publish_commit_status": False,
            "commit_status_context": "forgecruise/verify",
            "publish_pending_commit_status": False,
        }
    )
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=MockRunner(),
        host=host,
    )
    rt = engine.runtime
    calls: list[tuple[str, str, str, str]] = []
    in_flight = 0
    max_in_flight = 0

    def spy_set_status(
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        nonlocal in_flight, max_in_flight
        _ = target_url
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        time.sleep(0.02)
        calls.append((sha, state, context, description))
        in_flight -= 1

    host.set_commit_status = spy_set_status  # type: ignore[method-assign]

    # 1. Opt-in default (publish_commit_status=False) emits nothing
    assert rt.safe_publish_commit_status("a" * 40, "success", description="ok") is False
    assert calls == []

    # 2. Enabled with publish_pending_commit_status=False suppresses pending, emits terminal
    rt.config = cfg.model_copy(update={"publish_commit_status": True})
    assert rt.safe_publish_commit_status("a" * 40, "pending", description="running") is False
    assert calls == []
    assert (
        rt.safe_publish_commit_status(
            "a" * 40,
            "success",
            description="ok",
            target_branch="main",
            target_sha="b" * 40,
            profile_name="unit",
        )
        is True
    )
    assert len(calls) == 1
    assert calls[0][1] == "success"
    assert calls[0][3].startswith("target=main base=bbbbbbbbbbbb profile=unit | ok")

    # 3. Concurrent calls are serialized by per-runtime lock
    threads = [
        threading.Thread(
            target=rt.safe_publish_commit_status,
            args=("c" * 40, "success"),
            kwargs={"description": f"t-{idx}"},
        )
        for idx in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max_in_flight == 1

    # 4. Host RPC error is non-fatal, logged, and emits redacted run.commit_status_failed
    secret_tok = "ghp_" + "secretTokenValue" + "1234567890abcd"

    def failing_set_status(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError(f"503 upstream failed with token {secret_tok}")

    host.set_commit_status = failing_set_status  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        ok = rt.safe_publish_commit_status(
            "d" * 40,
            "failure",
            description="failed",
            spec_id="FIX-001",
            run_id="run-1",
        )
    assert ok is False
    assert any("Non-fatal error publishing commit status" in rec.message for rec in caplog.records)
    assert all(secret_tok not in rec.message for rec in caplog.records)
    events = runtime_store.list_events_by_types(["run.commit_status_failed"])
    assert len(events) == 1
    assert secret_tok not in events[0].message
    assert secret_tok not in str(events[0].payload)
    assert "[REDACTED]" in events[0].message


def test_execute_verify_and_ci_ordering_same_sha_retry_fast_verify_and_trial_merge(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    cfg = load_config(temp_repo).model_copy(
        update={
            "publish_commit_status": True,
            "commit_status_context": "forgecruise/verify",
            "publish_pending_commit_status": True,
            "verify_profiles": [
                VerifyProfileRule(name="main-ci", branches=["main"], default_verify_cmd="true")
            ],
        }
    )
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="status-order",
        title="Status publication ordering",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(
        temp_repo,
        runtime_store,
        ignored_pending_status_contexts=(cfg.commit_status_context,),
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=MockRunner(),
        host=host,
    )
    rt = engine.runtime
    wt, base_sha = sandbox.prepare_worktree(spec.id, f"fc/{spec.id}-{spec.slug}", "main")
    (wt / "app" / "x.py").write_text("X = 1\n", encoding="utf-8")
    head_sha = sandbox.commit_all(wt, "fix: add x")
    run = runtime_store.create_run(
        RunRecord(
            id="run-order",
            spec_id=spec.id,
            phase=RunPhase.VERIFYING,
            stage=RunStage.FULL,
            branch_name=f"fc/{spec.id}-{spec.slug}",
            target_branch="main",
            worktree_path=str(wt),
            base_sha=base_sha,
            head_sha=head_sha,
        )
    )

    events_seq: list[str] = []
    orig_ensure_pr = host.ensure_pull_request
    orig_get_pr = host.get_pull_request
    orig_set_status = host.set_commit_status

    def spy_ensure_pr(**kwargs: Any) -> PullRequestInfo:
        events_seq.append("push_and_pr")
        return orig_ensure_pr(**kwargs)

    def spy_get_pr(**kwargs: Any) -> PullRequestInfo | None:
        events_seq.append("poll_pr")
        return orig_get_pr(**kwargs)

    def spy_set_status(
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        events_seq.append(f"status:{state}:{context}:{description}")
        orig_set_status(sha, state, context, description=description, target_url=target_url)

    host.ensure_pull_request = spy_ensure_pr  # type: ignore[method-assign]
    host.get_pull_request = spy_get_pr  # type: ignore[method-assign]
    host.set_commit_status = spy_set_status  # type: ignore[method-assign]

    conv_cfg_deferred = ConvergenceConfig(
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
        max_autofix_rounds=1,
        verify_cmd="true",
        fast_verify_cmd="true",
        coding_runner=MockRunner(),
        review_runner=MockRunner(),
        sync_pr=True,
        sync_pr_after_local_checks=True,
        check_remote_ci=True,
    )

    # 1. fast_verify_cmd NEVER publishes commit status
    fv_status, run, _ = execute_fast_verify(
        rt,
        spec=spec,
        eval_spec=spec,
        run=run,
        worktree_path=wt,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=0,
        fast_verify_cmd="true",
        cfg=conv_cfg_deferred,
    )
    assert fv_status == "passed"
    assert events_seq == []

    # 2. Deferred PR sync suppresses pre-push pending, pushes, publishes success BEFORE poll_pr
    v_status, run, pr, _ = execute_verify_and_ci(
        rt,
        spec=spec,
        eval_spec=spec,
        run=run,
        worktree_path=wt,
        base_sha=base_sha,
        head_sha=head_sha,
        last_diff="",
        changed_files=["app/x.py"],
        round_num=0,
        current_pr=None,
        skip_local=False,
        cfg=conv_cfg_deferred,
        head_pushed=False,
    )
    assert v_status == "passed"
    assert pr is not None
    assert not any(ev.startswith("status:pending:") for ev in events_seq)
    push_idx = events_seq.index("push_and_pr")
    success_idx = next(
        i for i, ev in enumerate(events_seq) if ev.startswith("status:success:forgecruise/verify:")
    )
    poll_idx = events_seq.index("poll_pr")
    assert push_idx < success_idx < poll_idx
    assert f"target=main base={base_sha[:12]} profile=main-ci" in events_seq[success_idx]

    # 3. Same-SHA retry with stale self-authored failure clears it BEFORE polling
    orig_set_status(head_sha, "failure", "forgecruise/verify", "stale failure")
    events_seq.clear()
    conv_cfg_retry = ConvergenceConfig(
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
        max_autofix_rounds=1,
        verify_cmd="true",
        coding_runner=MockRunner(),
        review_runner=MockRunner(),
        sync_pr=True,
        sync_pr_after_local_checks=False,
        check_remote_ci=True,
    )
    v_status_retry, run, pr_retry, _ = execute_verify_and_ci(
        rt,
        spec=spec,
        eval_spec=spec,
        run=run,
        worktree_path=wt,
        base_sha=base_sha,
        head_sha=head_sha,
        last_diff="",
        changed_files=["app/x.py"],
        round_num=0,
        current_pr=pr,
        skip_local=False,
        cfg=conv_cfg_retry,
        head_pushed=True,
    )
    assert v_status_retry == "passed"
    assert pr_retry is not None and pr_retry.checks_status == CheckStatus.PASSED
    pending_idx = next(
        i for i, ev in enumerate(events_seq) if ev.startswith("status:pending:forgecruise/verify:")
    )
    success_idx_retry = next(
        i for i, ev in enumerate(events_seq) if ev.startswith("status:success:forgecruise/verify:")
    )
    poll_idx_retry = events_seq.index("poll_pr")
    assert pending_idx < success_idx_retry < poll_idx_retry

    # 4. trial_merge_verify publishes terminal success / failure with target metadata
    events_seq.clear()
    run, trial_ok, _, _ = run_trial_merge_verify(
        rt,
        spec,
        run,
        wt,
        base_sha,
        head_sha,
        "true",
        0,
    )
    assert trial_ok is True
    assert any(ev.startswith("status:pending:forgecruise/verify:") for ev in events_seq)
    assert any(
        ev.startswith(f"status:success:forgecruise/verify:target=main base={base_sha[:12]}")
        for ev in events_seq
    )

    events_seq.clear()
    run, trial_fail_ok, _, _ = run_trial_merge_verify(
        rt,
        spec,
        run,
        wt,
        base_sha,
        head_sha,
        "false",
        0,
    )
    assert trial_fail_ok is False
    assert any(
        ev.startswith(f"status:failure:forgecruise/verify:target=main base={base_sha[:12]}")
        for ev in events_seq
    )

    # 5. Pushed local verification timeout publishes terminal failure with timeout reason
    from forgecruise.workspace import _VerifyExecutionResult

    events_seq.clear()
    orig_run_verify = sandbox.run_verify

    def _timeout_verify(*args: Any, **kwargs: Any) -> _VerifyExecutionResult:
        _ = (args, kwargs)
        return _VerifyExecutionResult.create(
            command="true",
            exit_code=124,
            stderr="idle watchdog fired",
            duration_ms=50,
            timed_out=True,
            timeout_reason="idle",
        )

    sandbox.run_verify = _timeout_verify  # type: ignore[method-assign]
    try:
        v_status_to, run, _pr_to, _ = execute_verify_and_ci(
            rt,
            spec=spec,
            eval_spec=spec,
            run=run,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            last_diff="",
            changed_files=["app/x.py"],
            round_num=0,
            current_pr=pr,
            skip_local=False,
            cfg=conv_cfg_retry,
            head_pushed=True,
        )
    finally:
        sandbox.run_verify = orig_run_verify  # type: ignore[method-assign]
    assert v_status_to == "paused"
    assert any(ev.startswith("status:pending:forgecruise/verify:") for ev in events_seq)
    assert any(
        ev.startswith(f"status:failure:forgecruise/verify:target=main base={base_sha[:12]}")
        and "timed out (idle)" in ev
        for ev in events_seq
    )
