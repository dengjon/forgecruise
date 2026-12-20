import hmac
import json

import httpx
import pytest

from forgecruise.canonical import sha256_bytes
from forgecruise.models import Candidate, MergeIntent, MergeTier, Project, Run
from forgecruise.ports import VCSProvider
from forgecruise.vcs import (
    BitbucketCloudAdapter,
    BitbucketDCAdapter,
    GitHubAdapter,
    GitLabAdapter,
    LocalBareGitAdapter,
    build_vcs,
)
from forgecruise.vcs.common import fetch, git


@pytest.fixture
def local_case(tmp_path):
    source = tmp_path / "source"
    git(tmp_path, "init", "-b", "main", str(source))
    for name, value in [("user.name", "Fixture"), ("user.email", "fixture@example.org")]:
        git(source, "config", name, value)
    git(source, "commit", "--allow-empty", "-m", "base")
    base = git(source, "rev-parse", "HEAD")
    git(source, "switch", "-c", "work")
    (source / "demo").write_text("change")
    git(source, "add", "demo")
    git(source, "commit", "-m", "demo")
    head = git(source, "rev-parse", "HEAD")
    tree = git(source, "rev-parse", "HEAD^{tree}")
    project = Project(project_id="p", name="P", repo_path=str(source))
    run = Run(project_id="p", run_id="r", plan_id="plan", revision_id="rev", revision_digest="d")
    patch = (git(source, "diff", base, head) + "\n").encode()
    candidate = Candidate(
        candidate_id="c",
        run_id="r",
        revision_id="rev",
        head_sha=head,
        base_sha=base,
        local_merge_tree_sha=tree,
        patch_digest=sha256_bytes(patch),
    )
    intent = MergeIntent(
        intent_id="i",
        idempotency_key="k",
        run_id="r",
        bundle_id="b",
        bundle_digest="d",
        expected_head_sha=head,
        expected_merge_tree_sha=tree,
        target_branch="main",
        expected_base_sha=base,
        merge_tier=MergeTier.PROTECTED_AUTO_MERGE,
    )
    return (
        project,
        intent,
        dict(
            idempotency_key="pub", project=project, run=run, candidate=candidate, patch_bytes=patch
        ),
    )


def publish(adapter, case):
    project, intent, args = case
    assert isinstance(adapter, VCSProvider)
    assert adapter.read_snapshot(project, "main").base_sha == intent.expected_base_sha
    pub = adapter.publish_candidate(**args)
    intent.change_id = pub.change_id
    assert adapter.publish_candidate(**args) == pub
    assert adapter.publish_summary(
        project=project, change_id=pub.change_id, summary_markdown="Bundle ready"
    )
    return dict(project=project, intent=intent, idempotency_key="k", merge_tier=intent.merge_tier)


@pytest.mark.parametrize("mode", ["confirmed", "pending_202", "crash_after_merge", "unknown"])
def test_c05_c06_local_receipts(tmp_path, local_case, mode):
    project, intent, args = local_case
    vcs = build_vcs(project, tmp_path)
    request = publish(vcs, local_case)
    vcs.next_enqueue_mode = mode
    result = vcs.enqueue(**request)
    vcs = LocalBareGitAdapter(tmp_path)
    assert vcs.enqueue(**request) == result
    lookup = dict(project=project, intent=intent)
    if mode == "unknown":
        assert vcs.lookup(**lookup).status == "unknown"
        assert not vcs.cancel(**lookup)
        return
    if mode == "pending_202":
        assert vcs.lookup(**lookup).status == "pending"
        vcs.complete_async_merge(**lookup)
    observed = vcs.lookup(**lookup)
    assert observed.status == "merged"
    assert observed.actual_merge_tree_sha == intent.expected_merge_tree_sha
    assert observed.current_base_sha == observed.merge_commit_sha == intent.expected_head_sha
    assert git(project.repo_path, "rev-parse", "main") == intent.expected_base_sha
    assert not vcs.cancel(**lookup)


@pytest.mark.parametrize(
    "fault",
    [
        "approval_dismissed",
        "required_check_pending",
        "queue_changed",
        "check_issuer",
        "target",
        "head",
        "strict",
    ],
)
def test_c02_c03_c04_race(tmp_path, local_case, fault):
    project, intent, args = local_case
    vcs = LocalBareGitAdapter(tmp_path)
    request = publish(vcs, local_case)
    snap = vcs.read_snapshot(project, "main", intent.change_id)
    assert snap.mergeable
    if fault == "target":
        git(project.repo_path, "commit", "--allow-empty", "-m", "unrelated")
        vcs.push_target_branch(project, "main", git(project.repo_path, "rev-parse", "HEAD"))
    elif fault == "head":
        git(
            vcs.relay(project),
            "update-ref",
            "refs/heads/" + snap.branch_name,
            intent.expected_base_sha,
        )
    elif fault == "strict":
        vcs.set_strict_protection(False)
        assert vcs.capabilities(project, "main").merge_tier == MergeTier.GUIDED_MANUAL_MERGE
    else:
        setattr(vcs, fault, "other" if fault == "check_issuer" else True)
    result = vcs.enqueue(**request)
    assert result.status == "rejected"
    if fault == "required_check_pending":
        assert result.deferred_ci
        vcs.required_check_pending = False
        assert vcs.enqueue(**request).status == "confirmed"


def test_c05_publish_and_cancel(tmp_path, local_case):
    project, intent, args = local_case
    vcs = LocalBareGitAdapter(tmp_path)
    vcs.crash_after_publish = True
    with pytest.raises(OSError, match="disconnect"):
        vcs.publish_candidate(**args)
    vcs = LocalBareGitAdapter(tmp_path)
    pub = vcs.lookup_publication(project, args["candidate"], "pub")
    assert pub == vcs.publish_candidate(**args)
    vcs.next_enqueue_mode = "pending_202"
    assert vcs.enqueue(**publish(vcs, local_case)).status == "pending_202"
    assert vcs.cancel(project=project, intent=intent)
    assert vcs.lookup(project=project, intent=intent).status == "not_executed"


def test_c04_manual(tmp_path, local_case):
    project, intent, args = local_case
    vcs = LocalBareGitAdapter(tmp_path, strict_protection=False)
    intent.merge_tier = MergeTier.GUIDED_MANUAL_MERGE
    publish(vcs, local_case)
    assert vcs.lookup(project=project, intent=intent).status == "pending"
    vcs.complete_async_merge(project=project, intent=intent)
    assert (
        vcs.lookup(project=project, intent=intent).actual_merge_tree_sha
        == intent.expected_merge_tree_sha
    )


HOSTED = [GitHubAdapter, GitLabAdapter, BitbucketCloudAdapter, BitbucketDCAdapter]


@pytest.mark.parametrize("provider", [LocalBareGitAdapter, *HOSTED])
def test_c01_webhook_replay(tmp_path, provider):
    kwargs = {} if provider == LocalBareGitAdapter else {"project_id": "p"}
    adapter = provider(tmp_path, webhook_secret="key", **kwargs)
    body = json.dumps({"action": "approved", "pullrequest": {"id": 2}}).encode()
    envelope = dict(delivery="42", event="pullrequest:approved", body=body, signature="wrong")
    with pytest.raises(ValueError):
        adapter.normalize(envelope)
    envelope["signature"] = "sha256=" + hmac.digest(b"key", body, "sha256").hex()
    assert adapter.normalize(envelope).kind == "ReviewChanged"
    with pytest.raises(ValueError, match="Duplicate"):
        provider(tmp_path, webhook_secret="key", **kwargs).normalize(envelope)


@pytest.mark.parametrize("provider", HOSTED)
def test_c01_quota_and_conditionals(tmp_path, provider):
    calls = []

    def reply(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, json={"id": 1}, headers={"ETag": "abc"})
        assert request.headers["if-none-match"] == "abc"
        return httpx.Response(
            304 if len(calls) == 2 else 429, headers={"retry-after": "20"} if len(calls) > 2 else {}
        )

    adapter = provider(
        tmp_path,
        project_id="p",
        repository="u/r",
        token="offline",
        origin="https://dc.example" if provider == BitbucketDCAdapter else "",
        transport=httpx.MockTransport(reply),
    )
    assert adapter._request("") == adapter._request("") == {"id": 1}
    with pytest.raises(OSError, match="429"):
        adapter._request("")
    with pytest.raises(OSError, match="backoff"):
        adapter._request("")
    assert len(calls) == 3
    with pytest.raises(OSError, match="disabled"):
        adapter._request("", "POST")


class Native:
    """Real provider field names, offline transport and local Git transfer only."""

    merged = False
    approved = True
    pending = False
    strict = True
    disconnect = True
    merges = 0
    creates = 0

    def __init__(self, provider, case):
        self.provider = provider
        self.project, self.intent, self.args = case
        self.head = self.intent.expected_head_sha
        self.base = self.intent.expected_base_sha

    def change(self):
        head = self.head
        branch = self.branch
        common = dict(title=branch, id=7, state="MERGED" if self.merged else "OPEN")
        if self.provider == GitHubAdapter:
            return dict(
                title=branch,
                number=7,
                head=dict(ref=branch, sha=head, repo={"full_name": "u/r"}),
                base={"ref": "main"},
                state="open",
                mergeable_state="clean",
                mergeable=True,
                draft=False,
                merged=self.merged,
                merge_commit_sha=head if self.merged else None,
            )
        if self.provider == GitLabAdapter:
            return dict(
                title=branch,
                iid=7,
                source_branch=branch,
                target_branch="main",
                sha=head,
                source_project_id=1,
                target_project_id=1,
                state="merged" if self.merged else "opened",
                merge_commit_sha=head,
                detailed_merge_status="mergeable",
                head_pipeline=dict(id=8, sha=head, status="pending" if self.pending else "success"),
            )
        if self.provider == BitbucketCloudAdapter:
            return dict(
                **common,
                source=dict(
                    branch={"name": branch}, commit={"hash": head}, repository={"full_name": "u/r"}
                ),
                destination=dict(branch={"name": "main"}),
                merge_commit={"hash": head},
                participants=[dict(user={"uuid": "1"}, approved=self.approved, role="REVIEWER")],
            )
        return dict(
            **common,
            fromRef=dict(id="refs/heads/" + branch, latestCommit=head, repository={"id": 1}),
            toRef=dict(id="refs/heads/main", repository={"id": 1}),
            reviewers=[
                dict(user={"name": "avis"}, lastReviewedCommit=head, approved=self.approved)
            ],
        )

    def reply(self, request):
        url = request.url.path
        if request.method == "PUT":
            assert self.provider == GitHubAdapter
            assert json.loads(request.content)["sha"] == self.head
            self.merges += 1
            self.merged = True
            raise httpx.ReadTimeout("lost result")
        if request.method == "POST":
            if url.endswith(("/comments", "/notes")):
                return httpx.Response(201, json={})
            self.creates += 1
            self.branch = json.loads(request.content)["title"]
            if self.disconnect:
                raise httpx.ReadTimeout("lost publication")
            return httpx.Response(201, json=self.change())
        head = self.head
        if url.endswith("/7"):
            data = self.change()
        elif url.endswith(("/pulls", "/merge_requests", "/pullrequests", "/pull-requests")):
            data = (
                [self.change()]
                if self.provider in (GitHubAdapter, GitLabAdapter)
                else {"values": [self.change()]}
            )
        elif url.endswith("/main"):
            data = dict(
                id=self.base, commit=dict(id=self.base, sha=self.base), target=dict(hash=self.base)
            )
        elif url.endswith("/protection"):
            data = dict(
                enforce_admins=dict(enabled=True),
                required_pull_request_reviews=dict(
                    required_approving_review_count=1, dismiss_stale_reviews=True
                ),
                required_status_checks=dict(
                    strict=self.strict, checks=[dict(context="ci", app_id=3)], contexts=["ci"]
                ),
            )
        elif url.endswith("/reviews"):
            data = [
                dict(
                    user={"login": "avis"},
                    commit_id=head,
                    state="APPROVED" if self.approved else "DISMISSED",
                )
            ]
        elif url.endswith("/check-runs"):
            data = dict(
                total_count=1,
                check_runs=[
                    dict(
                        name="ci",
                        head_sha=head,
                        app={"id": 3},
                        conclusion="success",
                        status="queued" if self.pending else "completed",
                    )
                ],
            )
        elif url.endswith("/status"):
            data = dict(total_count=0, statuses=[], sha=head)
        elif url.endswith("/approval_state"):
            data = dict(rules=[dict(name="rule", approved=self.approved, approvals_required=1)])
        elif url.endswith(("/builds", "/statuses")):
            data = dict(
                values=[
                    dict(type="ci", key="ci", state="INPROGRESS" if self.pending else "SUCCESSFUL")
                ]
            )
        elif url.endswith("/merge"):
            data = dict(canMerge=True, vetoes=[])
        else:
            data = dict(id=1, permissions=dict(push=True, admin=False))
        return httpx.Response(200, json=data)

    def adapter(self, tmp_path):
        adapter = self.provider(
            tmp_path,
            project_id="p",
            repository="u/r",
            token="offline",
            write=True,
            origin="https://dc.example" if self.provider == BitbucketDCAdapter else "",
            transport=httpx.MockTransport(self.reply),
        )

        def pull(project, target):
            fetch(adapter.relay(project), project.repo_path, self.head)
            return self.head

        adapter._pull = pull
        adapter._push = lambda *args: None
        return adapter


@pytest.mark.parametrize("provider", HOSTED)
def test_c02_through_c06_hosted(tmp_path, local_case, provider):
    native = Native(provider, local_case)
    project, intent, args = local_case
    adapter = native.adapter(tmp_path)
    with pytest.raises(OSError, match="transport"):
        adapter.publish_candidate(**args)
    adapter = native.adapter(tmp_path)
    pub = adapter.lookup_publication(project, args["candidate"], "pub")
    assert adapter.publish_candidate(**args) == pub
    assert native.creates == 1
    intent.change_id = pub.change_id
    assert adapter.publish_summary(project=project, change_id="7", summary_markdown="Bundle ready")
    lookup = dict(project=project, intent=intent)
    request = dict(**lookup, idempotency_key="k", merge_tier=intent.merge_tier)
    snap = adapter.read_snapshot(project, "main", "7")
    assert snap.approvals[0].state == "approved" and snap.checks[0].status == "passed"
    native.head = "f" * 40
    assert adapter.enqueue(**request).status == "rejected"
    native.head = intent.expected_head_sha
    native.base = "f" * 40
    assert adapter.enqueue(**request).status == "rejected"
    native.base = intent.expected_base_sha
    native.approved = False
    assert adapter.read_snapshot(project, "main", "7").approvals[0].state == "dismissed"
    assert adapter.enqueue(**request).status == "rejected"
    native.approved = True
    native.pending = True
    assert adapter.read_snapshot(project, "main", "7").checks[0].status == "pending"
    assert adapter.enqueue(**request).status == "rejected"
    native.pending = False
    native.strict = False
    assert adapter.capabilities(project, "main").merge_tier == MergeTier.GUIDED_MANUAL_MERGE
    assert adapter.enqueue(**request).status == "rejected"
    assert native.merges == 0
    if provider == GitHubAdapter:
        native.strict = True
        assert adapter.enqueue(**request).status == "unknown"
        adapter = native.adapter(tmp_path)
        assert adapter.enqueue(**request).status == "unknown"
        assert native.merges == 1
    else:
        intent.merge_tier = MergeTier.GUIDED_MANUAL_MERGE
        assert adapter.lookup(**lookup).status == "pending"
        native.merged = True
    result = adapter.lookup(**lookup)
    assert (
        result.status == "merged" and result.actual_merge_tree_sha == intent.expected_merge_tree_sha
    )
    assert not adapter.cancel(**lookup)
