"""Regressions for PR identity, publication, adapter, and reviewer safeguards."""

import subprocess
from unittest.mock import Mock, patch

import pytest
from forgecruise.ade.orca import OrcaAgentRunner
from forgecruise.config import (
    ConfigError,
    ReviewPolicyConfig,
    RunnerKind,
    load_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.engine._tick import resolve_runner_wiring
from forgecruise.hosts._common import GitHostError, HttpResponse
from forgecruise.hosts.bitbucket_cloud import BitbucketCloudAdapter
from forgecruise.hosts.bitbucket_server import BitbucketServerAdapter
from forgecruise.hosts.github import GitHubCLIAdapter
from forgecruise.hosts.gitlab import GitLabAdapter
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    FindingSeverity,
    NeedsHumanGate,
    PullRequestState,
    ReviewFinding,
    ReviewResult,
    RunPhase,
    RunRecord,
    SpecKind,
    StepKind,
)
from forgecruise.review import merge_and_dedupe_shard_findings
from forgecruise.runners._protocol import (
    RunnerExecutionError,
    parse_review_json,
    verdicts_from_structured,
)
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.workspace import GitWorktreeSandbox


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, text=True
    ).strip()


@pytest.fixture
def pending(temp_repo, runtime_store):
    cfg = load_config(temp_repo)
    specs = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    host = LocalGitAdapter(temp_repo, runtime_store)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=specs,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths),
        runner=MockRunner(),
        host=host,
    )
    spec = specs.create_spec(
        kind=SpecKind.FIX,
        slug="identity",
        title="PR identity",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec = specs.mark_ready(spec.id)
    branch = f"fc/{spec.id}-{spec.slug}"
    git(temp_repo, "checkout", "-b", branch)
    (temp_repo / "app/service.py").write_text("value = 1\n")
    git(temp_repo, "commit", "-am", "change")
    sha = git(temp_repo, "rev-parse", "HEAD")
    git(temp_repo, "checkout", "main")
    pr = host.ensure_pull_request(
        spec=spec, branch_name=branch, target_branch="main", head_sha=sha, body="test"
    )
    run = runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=spec.id,
            phase=RunPhase.NEEDS_HUMAN,
            needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
            branch_name=branch,
            target_branch="main",
            pr_number=pr.number,
            head_sha=sha,
            base_sha=git(temp_repo, "rev-parse", "HEAD"),
        )
    )
    runtime_store.record_verification(run.id, engine.runtime.verification_fingerprint(spec, sha))
    return engine, host, spec, run, pr


@pytest.mark.parametrize("changes", [{"target_branch": "master"}, {"branch_name": "other"}])
def test_approval_and_recovery_refuse_mismatched_branches(pending, changes):
    engine, host, spec, run, pr = pending
    wrong = pr.model_copy(update=changes)
    with (
        patch.object(host, "approve_pull_request") as approve,
        patch.object(host, "get_pull_request", return_value=wrong),
    ):
        with pytest.raises(ValueError, match="branch mismatch"):
            engine.approve_pr(spec.id)
        approve.assert_not_called()
    paused = engine.merge_queue.record_external_merge(
        spec, run, wrong.model_copy(update={"state": PullRequestState.MERGED})
    )
    assert paused.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert not engine.spec_store.get_spec(spec.id).archived


def test_approval_requires_pinned_open_run(pending):
    engine, host, spec, run, pr = pending
    with patch.object(host, "approve_pull_request") as approve:
        for kwargs in [{"expected_run_id": "old"}, {"expected_head_sha": "old"}]:
            with pytest.raises(ValueError):
                engine.approve_pr(spec.id, **kwargs)
        with patch.object(host, "get_pull_request", return_value=None), pytest.raises(ValueError):
            engine.approve_pr(spec.id, expected_run_id=run.id, expected_head_sha=pr.head_sha)
        approve.assert_not_called()


@pytest.mark.parametrize(
    "change", [None, {"target_branch": "master"}, {"head_sha": "other"}, {"approved": False}]
)
def test_locked_merge_rechecks_after_queuing(pending, change):
    engine, host, spec, run, pr = pending
    approved = pr.model_copy(update={"approved": True})
    final = approved.model_copy(update=change) if change else None
    with (
        patch.object(host, "get_pull_request", side_effect=[approved, final]) as read,
        patch.object(host, "merge_pull_request") as merge,
    ):
        result = engine.merge_queue.land(spec, run, approved)
        assert read.call_count == 2
        merge.assert_not_called()
    assert result.run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED


def test_local_dirty_index_rolls_back_and_preserves_source(pending, temp_repo):
    _, host, _, run, pr = pending
    dirty = temp_repo / "app/service.py"
    dirty.write_text("keep me\n")
    with pytest.raises(GitHostError, match="read-tree"):
        host.merge_pull_request(
            pr_number=pr.number,
            target_branch="main",
            commit_title="test",
            expected_head_sha=pr.head_sha,
        )
    assert git(temp_repo, "rev-parse", "main") == run.base_sha
    assert git(temp_repo, "rev-parse", pr.branch_name) == pr.head_sha
    assert dirty.read_text() == "keep me\n"
    assert host.get_pull_request(branch_name=pr.branch_name).state == PullRequestState.OPEN


def test_unpublished_local_merge_cannot_archive(pending, temp_repo, tmp_path):
    engine, host, spec, run, pr = pending
    origin = tmp_path / "remote.git"
    git(temp_repo, "init", "--bare", str(origin))
    git(temp_repo, "remote", "add", "origin", str(origin))
    git(temp_repo, "push", "origin", "main")
    host.merge_pull_request(pr_number=pr.number, target_branch="main", commit_title="local")
    assert engine.poll_approved_prs()[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert not engine.spec_store.get_spec(spec.id).archived
    git(temp_repo, "push", "origin", "main")
    assert engine.poll_approved_prs()[0].phase == RunPhase.MERGED


def test_resume_rechecks_new_checkout(pending, temp_repo, runtime_store):
    engine, host, spec, run, pr = pending
    engine.retry_spec(spec.id)
    git(temp_repo, "checkout", pr.branch_name)
    (temp_repo / "app/extra.py").write_text("NEW = True\n")
    git(temp_repo, "add", "app/extra.py")
    git(temp_repo, "commit", "-m", "advance")
    git(temp_repo, "checkout", "main")
    result = engine.converge_spec(spec, pr=pr, resume_verified_head_sha=run.head_sha)
    assert result.head_sha != run.head_sha
    assert {StepKind.REVIEW, StepKind.VERIFY} <= {
        s.kind for s in runtime_store.list_steps(result.id)
    }


def test_paused_promotion_reconciles_only_stored_pr(pending, runtime_store):
    engine, host, spec, run, pr = pending
    promo = spec.model_copy(update={"promote_from": pr.branch_name})
    runtime_store.update_run(
        run.model_copy(update={"needs_human_gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED})
    )
    host.merge_pull_request(
        pr_number=pr.number,
        target_branch="main",
        commit_title="promote",
        delete_source_branch=False,
    )
    with (
        patch.object(engine.spec_store, "list_specs", return_value=[promo]),
        patch.object(host, "get_pull_request", wraps=host.get_pull_request) as lookup,
    ):
        assert engine.inspect_pending_work()[0]["action"] == "record_external_merge"
        assert engine.poll_approved_prs()[0].phase == RunPhase.MERGED
        assert all(call.kwargs["pr_number"] == pr.number for call in lookup.call_args_list)


def test_github_queued_never_deletes(tmp_path):
    runner = Mock(
        return_value=subprocess.CompletedProcess([], 0, '{"state":"OPEN","mergeCommit":null}', "")
    )
    host = GitHubCLIAdapter(tmp_path, runner_fn=runner)
    with pytest.raises(GitHostError, match="queued"):
        host.merge_pull_request(
            pr_number=1, target_branch="main", commit_title="test", expected_head_sha="abc"
        )
    assert runner.call_args_list[0].args[0][-2:] == ["--match-head-commit", "abc"]
    assert all("DELETE" not in call.args[0] for call in runner.call_args_list)


def test_server_version_retry_refuses_new_head(tmp_path):
    host = BitbucketServerAdapter(tmp_path)
    pr = {"fromRef": {"latestCommit": "abc"}, "toRef": {"displayId": "main"}, "version": 1}
    newer = {**pr, "version": 2, "fromRef": {"latestCommit": "new"}}
    with (
        patch.object(host, "_repo_prefix", return_value=("", "", "", "")),
        patch.object(host, "_find_raw_pr", side_effect=[pr, newer]),
        patch.object(host, "_api_request", return_value=HttpResponse(409, b"")) as post,
        pytest.raises(GitHostError, match="head SHA"),
    ):
        host.merge_pull_request(
            pr_number=1, target_branch="main", commit_title="test", expected_head_sha="abc"
        )
    assert post.call_count == 1


def test_cloud_async_merge_is_not_success(tmp_path):
    host = BitbucketCloudAdapter(tmp_path)
    with (
        patch.object(host, "_repo_prefix", return_value=("", "", "", "", "")),
        patch.object(host, "_api_request", return_value=HttpResponse(202, b"")),
        pytest.raises(GitHostError, match="202"),
    ):
        host.merge_pull_request(pr_number=1, target_branch="main", commit_title="test")


def test_gitlab_pins_sha(tmp_path):
    host = GitLabAdapter(tmp_path, push_branch=False)
    with patch.object(
        host,
        "_api_json",
        side_effect=[
            {"sha": "abc", "target_branch": "main"},
            {"state": "merged", "merge_commit_sha": "done"},
        ],
    ) as api:
        assert (
            host.merge_pull_request(
                pr_number=1, target_branch="main", commit_title="test", expected_head_sha="abc"
            )
            == "done"
        )
        assert api.call_args.kwargs["payload"]["sha"] == "abc"


def test_incomplete_pagination_is_an_error(tmp_path):
    server = BitbucketServerAdapter(tmp_path)
    cloud = BitbucketCloudAdapter(tmp_path)
    lab = GitLabAdapter(tmp_path)
    with patch.object(
        server, "_api_request", return_value=HttpResponse(200, b'{"isLastPage":false,"values":[]}')
    ):
        assert server._fetch_build_statuses("https://example.org", "abc")[1]
    with patch.object(
        cloud,
        "_api_request",
        return_value=HttpResponse(200, b'{"values":[],"next":"https://example.org/next"}'),
    ):
        assert cloud._fetch_build_statuses("https://example.org", "abc")[1]
    with patch.object(
        lab, "_api_request", return_value=HttpResponse(200, b"[]", {"X-Next-Page": "2"})
    ):
        assert lab._fetch_commit_statuses("abc")[1]


def test_orca_never_reviews(temp_repo):
    with pytest.raises(ConfigError):
        ReviewPolicyConfig(skeptic_verifier_runner=RunnerKind.ORCA)
    runner = MockRunner()
    review, _, converge_review = resolve_runner_wiring(
        config=load_config(temp_repo),
        runner=runner,
        review_runner=None,
        converge_runner=OrcaAgentRunner(),
        converge_review_runner=None,
    )
    assert review is converge_review is runner


@pytest.mark.parametrize(
    "payload",
    ['{"summary":"invalid"}', '{"findings":null}', '{"findings":["major"]}', '{"findings":'],
)
def test_invalid_final_payload_never_reuses_example(payload):
    with pytest.raises(RunnerExecutionError):
        parse_review_json('Example {"findings":[]}\n' + payload, run_id="r", round_num=0)


@pytest.mark.parametrize("data", [{}, {"verdicts": None}, {"verdicts": ["major"]}])
def test_invalid_verdicts_rejected(data):
    with pytest.raises(RunnerExecutionError):
        verdicts_from_structured(data)


@pytest.mark.parametrize("separate", [True, False])
def test_distinct_nearby_defects_survive_dedupe(separate):
    first = ReviewFinding(
        id="1",
        run_id="r",
        round_num=0,
        file_path="a.py",
        line=40,
        severity=FindingSeverity.MAJOR,
        category="security",
        title="Missing tenant validation",
    )
    second = first.model_copy(
        update={
            "id": "2",
            "line": 43,
            "category": "correctness",
            "title": "Missing expiry validation",
        }
    )
    groups = [[first], [second]] if separate else [[first, second]]
    results = [ReviewResult(summary="test", findings=g) for g in groups]
    assert len(merge_and_dedupe_shard_findings(results, run_id="r", round_num=0).findings) == 2


def test_missing_live_pr_never_uses_stale_approved_snapshot(pending):
    engine, host, spec, run, pr = pending
    with (
        patch.object(host, "get_pull_request", return_value=None),
        patch.object(host, "merge_pull_request") as merge,
    ):
        result = engine.merge_queue.land(spec, run, pr.model_copy(update={"approved": True}))
        merge.assert_not_called()
    assert result.run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED


def test_queued_merge_recheck_keeps_open_spec(pending):
    engine, host, spec, run, pr = pending
    approved = pr.model_copy(update={"approved": True})
    with (
        patch.object(host, "get_pull_request", return_value=approved) as lookup,
        patch.object(host, "merge_pull_request", side_effect=GitHostError("queued")) as merge,
    ):
        result = engine.merge_queue.land(spec, run, approved)
        assert merge.call_args.kwargs["expected_head_sha"] == run.head_sha
        assert lookup.call_count == 3
    assert not result.merged
    assert result.run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert not engine.spec_store.get_spec(spec.id).archived


def test_source_tip_changed_during_merge_survives_cleanup(pending, temp_repo):
    _, host, _, run, pr = pending
    original = host._run_git

    def change_before_delete(args, **kwargs):
        if args[:2] == ["update-ref", "-d"]:
            git(temp_repo, "update-ref", args[2], run.base_sha, pr.head_sha)
        return original(args, **kwargs)

    with patch.object(host, "_run_git", side_effect=change_before_delete):
        host.merge_pull_request(
            pr_number=pr.number,
            target_branch="main",
            commit_title="test",
            expected_head_sha=pr.head_sha,
        )
    assert git(temp_repo, "rev-parse", run.branch_name) == run.base_sha


def test_revised_contract_invalidates_approval_and_resume(pending):
    engine, host, spec, run, _ = pending
    changed = spec.model_copy(update={"verify_cmd": "false"})
    engine.spec_store.save_spec(changed)
    with (
        patch.object(host, "approve_pull_request") as approve,
        pytest.raises(ValueError, match="evidence"),
    ):
        engine.approve_pr(spec.id)
    approve.assert_not_called()
    assert not engine.store.verification_matches(
        run.id, engine.runtime.verification_fingerprint(changed, run.head_sha)
    )


def test_cancel_before_host_approval(pending):
    import threading

    engine, host, spec, _, _ = pending
    stop = threading.Event()
    stop.set()
    with (
        patch.object(host, "approve_pull_request") as approve,
        pytest.raises(ValueError, match="cancelled"),
    ):
        engine.approve_pr(spec.id, stop_event=stop)
    approve.assert_not_called()


def test_recovery_rejects_changed_merged_head(pending):
    engine, _, spec, run, pr = pending
    merged = pr.model_copy(update={"state": PullRequestState.MERGED, "head_sha": "new"})
    result = engine.merge_queue.record_external_merge(spec, run, merged)
    assert result.phase == RunPhase.NEEDS_HUMAN
    assert not engine.spec_store.get_spec(spec.id).archived


def test_gitlab_rebase_must_not_merge_changed_head(tmp_path):
    from forgecruise.models import MergeStrategy

    host = GitLabAdapter(tmp_path, push_branch=False)
    initial = {"target_branch": "main", "sha": "old"}
    with (
        patch.object(host, "_api_json", side_effect=[initial, {}, dict(initial, sha="new")]) as api,
        pytest.raises(GitHostError, match="rebase"),
    ):
        host.merge_pull_request(
            pr_number=1,
            target_branch="main",
            commit_title="merge",
            merge_strategy=MergeStrategy.REBASE,
            expected_head_sha="old",
        )
    assert all(not call.args[1].endswith("/merge") for call in api.call_args_list)


def test_unconfirmed_merges_are_not_success(tmp_path):
    lab = GitLabAdapter(tmp_path, push_branch=False)
    with (
        patch.object(lab, "_api_json", return_value={"state": "opened", "sha": "old"}),
        pytest.raises(GitHostError),
    ):
        lab.merge_pull_request(pr_number=1, target_branch="main", commit_title="merge")
    server = BitbucketServerAdapter(tmp_path)
    pr = {
        "fromRef": {"latestCommit": "abc", "displayId": "feature"},
        "toRef": {"displayId": "main"},
    }
    with (
        patch.object(server, "_repo_prefix", return_value=("", "", "", "")),
        patch.object(server, "_find_raw_pr", return_value=pr),
        patch.object(server, "_api_request", return_value=HttpResponse(202, b"{}")),
        patch.object(server, "_delete_source_branch_best_effort") as delete,
        pytest.raises(GitHostError),
    ):
        server.merge_pull_request(pr_number=1, target_branch="main", commit_title="merge")
    delete.assert_not_called()


def test_cloud_short_sha_and_invalid_pagination(tmp_path):
    cloud = BitbucketCloudAdapter(tmp_path)
    with patch.object(cloud, "_api_json", return_value={"hash": "a" * 40}):
        assert cloud._full_head("https://example.org", "a" * 12) == "a" * 40
    with (
        patch.object(
            cloud,
            "_api_request",
            return_value=HttpResponse(200, b'{"values":[],"next":"https://example.org/next"}'),
        ),
        pytest.raises(GitHostError),
    ):
        cloud._paginate_values("https://example.org/next", strict=True)


def test_fenced_json_allows_embedded_backticks():
    fence = chr(96) * 3
    _, findings = parse_review_json(
        fence + 'json\n{"findings":[{"detail":"' + fence + '"}]}\n' + fence, run_id="r", round_num=1
    )
    assert findings[0].detail == fence
