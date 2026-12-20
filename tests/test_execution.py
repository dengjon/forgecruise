"""M3/M4 Git integration and opt-in real, networkless Linux Docker cases."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from forgecruise.errors import InfraError, ProtectedPathViolationError
from forgecruise.execution import build_execution, model_command
from forgecruise.execution.docker import Output, command, endpoint, image_id
from forgecruise.execution.worktree import git, worktree
from forgecruise.models import Attempt, AttemptState, Candidate, Clause, PlanRevision, Project, Run
from forgecruise.storage.object_store import InMemoryObjectStore

docker = pytest.mark.skipif(
    os.environ.get("FORGECRUISE_DOCKER_TEST") != "1",
    reason="set FORGECRUISE_DOCKER_TEST=1 and FORGECRUISE_IMAGE to exercise Docker",
)


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.delenv("FORGECRUISE_OFFLINE_FILES", raising=False)
    repo = tmp_path / "repository"
    repo.mkdir()
    git(repo, "init", "--initial-branch=main")
    (repo / "tests").mkdir()
    (repo / "tests" / "check.py").write_text(
        "print('frozen test')\nassert open('app').read()=='pass'\n"
    )
    (repo / "app").write_text("initial")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline")
    # A deliberately failing hook should never be invoked.
    hook = repo / ".git/hooks/post-checkout"
    hook.write_text("#!/bin/sh\nexit 9\n")
    hook.chmod(0o755)
    project = Project(project_id="p", name="test", repo_path=str(repo))
    rev = PlanRevision(
        revision_id="r",
        plan_id="p1",
        seq=1,
        project_id="p",
        author="a",
        title="test",
        clauses=[Clause(clause_id="c", title="test")],
        protected_paths=["tests/"],
        verify_commands=["python3 tests/check.py"],
    )
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    run = Run(
        run_id="run",
        revision_digest="r",
        revision_id="r",
        plan_id="p1",
        project_id="p",
        target_baseline_sha=base,
    )
    agent, verifier = build_execution(project, tmp_path / "state", "offline")
    agent.files = {"app": "pass"}
    return agent, verifier, run, rev


def attempt(node):
    return Attempt(
        attempt_id="att",
        run_id="run",
        node_id=node.node_id,
        attempt_seq=1,
        lease_epoch=1,
        agent_adapter="offline",
        session_id="dev",
    )


def candidate(case, patch, paths):
    agent, _, run, rev = case
    store = InMemoryObjectStore()
    att = attempt(agent.plan(run, rev).nodes[0])
    att.patch_digest = store.put(patch)
    att.changed_paths = paths
    att.state = AttemptState.SUCCEEDED
    merged, head, tree = agent.materialize(run, rev, [att], store, run.target_baseline_sha)
    assert git(agent.repo, "rev-parse", head + "^{tree}").decode().strip() == tree
    return Candidate(
        candidate_id="cand",
        run_id=run.run_id,
        revision_id=rev.revision_id,
        base_sha=run.target_baseline_sha,
        head_sha=head,
        local_merge_tree_sha=tree,
        patch_digest=store.put(merged),
    ), merged


def test_worktree_multiple_candidates(case):
    agent, _, run, rev = case

    def change(content):
        with worktree(agent.repo, agent.state, run.target_baseline_sha) as tree:
            src = tree.checkout()
            assert not (tree.root / ".git").exists()
            (tree.root / "app").write_text(content)
            patch, paths = tree.capture(src, rev, ["app"])
        cand, patch = candidate(case, patch, paths)
        assert git(agent.repo, "show", cand.head_sha + ":app").decode() == content
        with worktree(agent.repo, agent.state, cand.base_sha) as tree:
            tree.candidate(cand, patch, rev)
            cand.local_merge_tree_sha = "invalid"
            with pytest.raises(ProtectedPathViolationError):
                tree.candidate(cand, patch + b" ", rev)
        return cand.head_sha

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(change, ["one", "two"])
    assert a != b
    assert (agent.repo / "app").read_text() == "initial"
    assert git(agent.repo, "status", "--porcelain") == b""
    assert not list(agent.state.iterdir())


@pytest.mark.parametrize("fault", ["link", "binary", "hook", "protected", "untracked", "hardlink"])
def test_tamper(case, fault):
    agent, _, run, rev = case
    with worktree(agent.repo, agent.state, run.target_baseline_sha) as tree:
        src = tree.checkout()
        if fault == "link":
            (tree.root / "secret").symlink_to("/etc/passwd")
        if fault == "hardlink":
            (tree.root / "secret").hardlink_to(tree.root / "app")
        if fault == "binary":
            (tree.root / "app").write_bytes(b"\0\1")
        if fault == "hook":
            (tree.root / ".git/hooks").mkdir(parents=True)
        if fault == "protected":
            (tree.root / "tests/check.py").write_text("pass")
            rev.approved_paths = ["tests/other.py"]
        if fault == "untracked":
            (tree.root / "sneaky").write_text("oops")
        with pytest.raises(ProtectedPathViolationError):
            tree.capture(src, rev, ["app", "tests/check.py"])


def test_cli_and_relay(monkeypatch, tmp_path):
    monkeypatch.setenv("FORGECRUISE_OPENAI_API_KEY", "not-a-real-key")
    assert endpoint("codex", "/v1/responses")[0] == "https://api.openai.com/v1/responses"
    for route in ["//other.invalid", "/v1/responses?host=other.invalid", "/v1/models"]:
        with pytest.raises(InfraError):
            endpoint("codex", route)
    for provider in ["codex", "antigravity"]:
        argv = model_command(provider, "review", True)
        assert ("read-only" if provider == "codex" else "plan") in argv
        if os.getuid() and os.getgid():
            args = command("name", "image", tmp_path, argv, True, True)
            assert "not-a-real-key" not in repr(args)
            assert "--network=none" in args
            assert args.count("--mount") == 1 and "--read-only" in args
            assert args[args.index("--mount") + 1].endswith(",readonly")
    out = Output()
    for event in [
        {"type": "thread.started", "thread_id": "id"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
        {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 7}},
    ]:
        out.event(json.dumps(event))
    assert (out.tokens_used, out.session, out.message) == (12, "id", "ok")
    out = Output()
    out.agy_event(b'{"event":"init","init":{"conversation_id":"session"}}')
    out.agy_event(
        b'{"event":"result","result":{"conversation_id":"session","response":"ok",'
        b'"status":"SUCCESS","usage":{"total_tokens":12}}}'
    )
    assert (out.tokens_used, out.message) == (12, "ok")


def test_unavailable_image_no_fallback(case, monkeypatch):
    agent, _, run, rev = case
    monkeypatch.setattr(
        "forgecruise.execution.docker.subprocess.check_output", lambda *a, **kw: b"[]"
    )
    node = agent.plan(run, rev).nodes[0]
    with pytest.raises(InfraError):
        agent.start(run, rev, node, attempt(node))


@docker
@pytest.mark.parametrize("approved", [False, True])
def test_docker_sealed_validation(case, approved):
    agent, verifier, run, rev = case
    if approved:
        rev.approved_paths = ["tests/check.py"]
        agent.files = {"tests/check.py": "print('proposed test')\n", "app": "broken"}
    node = agent.plan(run, rev).nodes[0]
    result = agent.start(run, rev, node, attempt(node))
    assert result.succeeded, (result.error, result.logs)
    cand, patch = candidate(case, result.patch_bytes, result.changed_paths)
    check = verifier.verify(run, rev, cand, patch)
    assert check.passed != approved, check.test_log
    assert b"frozen test" in check.test_log
    if approved:
        assert b"proposed test" in check.test_log
        assert list(check.command_exit_codes.values()) == [1, 0]
    review = verifier.review(run, rev, cand, patch, {"dev"}, {"offline"})
    assert review.passed and review.reviewer_session_id != "dev"
    assert (agent.repo / "app").read_text() == "initial"


@docker
def test_networkless_watchdog(case, monkeypatch):
    agent, _, run, _ = case
    monkeypatch.setenv("GH_TOKEN", "private")
    image = image_id(agent.docker.image)
    with worktree(agent.repo, agent.state, run.target_baseline_sha) as tree:
        tree.checkout()
        script = """
import os,pathlib,socket,time
assert 'GH_TOKEN' not in os.environ
assert not os.path.exists('.git') and not os.path.exists('/var/run/docker.sock')
assert socket.if_nameindex()==[(1,'lo')]
try:
    pathlib.Path('oops').write_text('unexpected')
except OSError:
    pass
else:
    raise AssertionError('writable')
print('checked',flush=True)
time.sleep(10)
"""
        agent.docker.silence = 1800
        output = agent.docker.run(
            "deadline", image, tree.root, ["python3", "-c", script], True, run
        )
        assert b"checked" in output.log, output
        assert output.error == "Watchdog timeout"


@docker
def test_preflight(case):
    agent, *_ = case
    manifest = agent.preflight()
    assert manifest["docker_image"].startswith("sha256:")
    assert manifest["uid"] == str(os.getuid())


def test_label_scoped_cleanup(case, monkeypatch):
    agent, *_ = case
    calls = []

    def listing(args, **kwargs):
        assert "label=" + agent.docker.label in args
        return ("other\nfc-short\nfc-" + "a" * 32 + "\n").encode()

    monkeypatch.setattr("forgecruise.execution.preflight.subprocess.check_output", listing)
    monkeypatch.setattr(
        "forgecruise.execution.preflight.subprocess.run", lambda args, **kwargs: calls.append(args)
    )
    assert agent.cleanup_orphans() == 1
    assert calls == [["docker", "rm", "--force", "fc-" + "a" * 32]]


@docker
def test_locked_baseline_survives_target_changes(case):
    agent, verifier, run, rev = case
    run.approved_baseline_sha = run.target_baseline_sha
    (agent.repo / "tests/check.py").write_text("print('new baseline')\n")
    git(agent.repo, "commit", "-am", "updated checks")
    run.target_baseline_sha = git(agent.repo, "rev-parse", "HEAD").decode().strip()
    agent.files = {"app": "broken"}
    node = agent.plan(run, rev).nodes[0]
    result = agent.start(run, rev, node, attempt(node))
    cand, patch = candidate(case, result.patch_bytes, result.changed_paths)
    output = verifier.verify(run, rev, cand, patch)
    assert list(output.command_exit_codes.values()) == [1, 0]
    assert b"frozen test" in output.test_log and b"new baseline" in output.test_log


@docker
@pytest.mark.parametrize("provider", ["codex", "antigravity"])
def test_networkless_cli_relay(case, provider, monkeypatch):
    """Exercise real Docker stdio framing with a fake CLI and an in-memory HTTP endpoint."""
    from contextlib import contextmanager

    import httpx

    monkeypatch.setenv("FORGECRUISE_OPENAI_API_KEY", "fixture")

    requests = []

    @contextmanager
    def fixture(method, url, **kwargs):
        requests.append((method, url, kwargs))
        yield httpx.Response(200, headers={"Content-Type": "application/json"}, content=b'{"ok":1}')

    monkeypatch.setattr(httpx, "stream", fixture)
    # No administrative network or auth volume in tests. Keep --network=none.
    monkeypatch.setattr("forgecruise.execution.docker.configure", lambda args, env: args)
    agent, _, run, _ = case
    code = """
import os,sys,json,urllib.request
assert not any('fixture' in item for item in os.environ.values())
if sys.argv[1]=='codex':
    assert os.getenv('OPENAI_API_KEY')=='relay'
    with urllib.request.urlopen('http://127.0.0.1:8787/v1/responses',data=b'{}',timeout=3) as reply:
        assert json.load(reply)=={'ok':1}
    print(json.dumps({'type':'turn.completed','usage':{'input_tokens':4,'output_tokens':9}}))
else:
    assert not os.getenv('OPENAI_API_KEY')
    print(json.dumps({'event':'init','init':{'conversation_id':'agy-id'}}))
    print(json.dumps({'event':'step_update','step_update':{'conversation_id':'agy-id',
          'usage':{'total_tokens':7}}}))
    print(json.dumps({'event':'result','result':{'conversation_id':'agy-id','status':'SUCCESS',
          'response':'ok','usage':{'total_tokens':13}}}))
"""
    with worktree(agent.repo, agent.state, run.target_baseline_sha) as tree:
        tree.checkout()
        output = agent.docker.run(
            "bridge",
            image_id(agent.docker.image),
            tree.root,
            ["python3", "-I", "-c", code, provider],
            True,
            run,
            provider,
        )
    assert output.code == 0 and output.tokens_used == 13, output
    if provider == "antigravity":
        assert output.message == "ok" and output.session == "agy-id" and not requests
        return
    assert len(requests) == 1
    method, url, kwargs = requests[0]
    assert method == "POST" and url.startswith("https://") and not kwargs["trust_env"]
    assert not kwargs["follow_redirects"] and "fixture" in str(kwargs["headers"])


def test_git_conflict_is_distinct_from_invalid_patch(case):
    from forgecruise.errors import PatchConflictError

    agent, _, run, _ = case
    repo = agent.repo
    (repo / "app").write_text("mine")
    patch = git(repo, "diff", run.target_baseline_sha)
    (repo / "app").write_text("upstream")
    git(repo, "commit", "-am", "upstream")
    after = git(repo, "rev-parse", "HEAD").decode().strip()
    with worktree(repo, agent.state, after) as tree:
        with pytest.raises(PatchConflictError):
            tree.stage(patch)
        with pytest.raises(ProtectedPathViolationError):
            tree.stage(b"invalid patch")
        assert tree.changed(after) == []


def test_incomplete_review_retains_paid_usage(case, monkeypatch):
    agent, verifier, run, rev = case
    (agent.repo / "app").write_text("pass")
    cand, patch = candidate(case, git(agent.repo, "diff", run.target_baseline_sha), ["app"])
    verifier.provider = "codex"
    output = Output(code=0, tokens_used=123, wall_ms=456, message="invalid JSON")
    monkeypatch.setattr("forgecruise.execution.image_id", lambda image: "fixture")
    monkeypatch.setattr(verifier.docker, "run", lambda *args: output)
    with pytest.raises(InfraError) as error:
        verifier.review(run, rev, cand, patch, set(), set())
    assert error.value.details == {"tokens_used": 123, "wall_ms": 456}
