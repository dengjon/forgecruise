"""Seeded, offline L1 regression. Actual app, WAL, Docker, Git and evidence."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from forgecruise.api.app import create_app
from forgecruise.api.auth import enroll
from forgecruise.engine import ForgeCruiseEngine
from forgecruise.errors import (
    ForgeCruiseError,
    InfraError,
    ProtectedPathViolationError,
    ValidationError,
)
from forgecruise.execution import DockerAgent, DockerVerifier
from forgecruise.execution.docker import Docker
from forgecruise.execution.worktree import git, worktree
from forgecruise.models import RunState, TaskGraph, TaskNode
from forgecruise.storage.object_store import LocalObjectStore
from forgecruise.storage.sqlite_repo import SQLiteRepository
from forgecruise.vcs import LocalBareGitAdapter

TEST = """
from pathlib import Path
import os,socket
assert not Path('.git').exists()
assert not Path('/var/run/docker.sock').exists()
assert socket.if_nameindex()==[(1,'lo')]
assert os.statvfs('/work').f_flag & os.ST_RDONLY
files=list(Path('src').glob('*.txt'))
assert files and all(path.read_text()!='defect' for path in files)
"""


def check(ok: bool, message: str) -> None:
    if not ok:
        raise InfraError("L1: " + message)


class FixtureAgent(DockerAgent):
    """Inject deterministic node inputs. All file writes still happen inside Docker."""

    def plan(self, run, revision):
        nodes = [
            TaskNode(
                node_id=name,
                clause_ids=["C1"],
                read_paths=["src/"],
                write_paths=[f"src/{run.plan_id}-{name}.txt"],
            )
            for name in (["a", "b"] if run.plan_id == "normal" else ["a"])
        ]
        return TaskGraph(graph_id="g-" + run.run_id, run_id=run.run_id, nodes=nodes)

    def offline_files(self, run, revision, node, attempt):
        content = f"{revision.title}-{attempt.attempt_seq}"
        if run.plan_id == "repair" and attempt.attempt_seq == 1:
            content = "defect"
        return {node.write_paths[0]: content}


class Lab:
    def __init__(self, root: Path, seed: int, policy: str):
        self.seed = seed
        self.policy = policy
        self.source = root / "repo"
        self.source.mkdir()
        git(self.source, "init", "--initial-branch=main")
        (self.source / "tests").mkdir()
        (self.source / "tests/check.py").write_text(TEST)
        git(self.source, "add", ".")
        git(self.source, "commit", "-m", "seed")
        self.repo = SQLiteRepository(root / "l1.db")
        self.agent = FixtureAgent(self.source, root / "trees", Docker(), "offline")
        self.engine = ForgeCruiseEngine(
            repo=self.repo,
            object_store=LocalObjectStore(root / "objects"),
            agent=self.agent,
            verifier=DockerVerifier(self.source, self.agent.state, self.agent.docker, "offline"),
            vcs=LocalBareGitAdapter(root),
        )
        self.project = self.engine.create_project(
            project_id="lab", name="L1", repo_path=str(self.source)
        )
        self.keys = {
            name: enroll(self.engine, name, name + "@lab.invalid", "engineer")
            for name in ["author", "reviewer"]
        }
        self.client = TestClient(create_app(self.engine))

    def request(self, path, payload, version="*", actor="author", method="POST", expected=None):
        result = self.client.request(
            method,
            "/v1/" + path,
            json=payload,
            headers={
                "Authorization": "Bearer " + self.keys[actor],
                "Idempotency-Key": uuid4().hex,
                "If-Match": version,
            },
        )
        if expected:
            check(result.status_code == expected, f"expected {expected} at {path}")
        else:
            check(
                result.is_success, f"{path} failed with {result.status_code}: {result.text[:250]}"
            )
        return result.json()

    def draft(self, name, dep=None):
        draft = {
            "title": f"{self.seed}-{name}",
            "policy_version": self.policy,
            "clauses": [{"clause_id": "C1", "title": "fixture contract " + str(self.seed)}],
            "designated_acceptor": "reviewer",
            "verify_commands": ["python3 -I tests/check.py"],
            "budget_limits": {"max_concurrent_slots": 1 if self.policy == "policy-v1" else 2},
        }
        if dep:
            draft["dependencies"] = [
                {
                    "upstream_plan_id": dep["plan_id"],
                    "upstream_revision_id": dep["revision_id"],
                    "contract_digest": dep["contract_digest"],
                }
            ]
        return draft

    def schedule(self, name, *, prior=None, dep=None):
        draft = self.draft(name, dep)
        if prior:
            draft["title"] += " revised"
            draft["clauses"][0]["title"] += " v2"
            self.request(
                f"plans/{name}/draft",
                {"draft": draft},
                self.repo.get_plan(name).etag,
                method="PATCH",
            )
        else:
            self.request("plans", {"plan_id": name, "project_id": "lab", "draft": draft})
        payload = {"supersedes_revision_id": prior["revision_id"]} if prior else {}
        rev = self.request(f"plans/{name}/revisions", payload, self.repo.get_plan(name).etag)
        digest = rev["content_digest"]
        approval = self.request(
            f"revisions/{rev['revision_id']}/approve",
            {"expected_digest": digest, **payload},
            digest,
            "reviewer",
        )
        return rev, approval["runId"]

    def ready(self, run_id):
        run = self.engine.drive_run(run_id)
        check(run.state == RunState.READY, f"{run.plan_id} stopped at {run.state} {run.substate}")
        bundle = self.repo.get_bundle(run.active_bundle_id)
        check(bundle.tests_passed and bundle.review_passed and bundle.valid, "missing M4 evidence")
        return bundle

    def decide(self, bundle, action):
        payload = {"digest": bundle.bundle_digest, "action": action}
        if action == "return":
            payload.update(
                clauses=["C1"],
                actual="missing boundary",
                expected="handle boundary",
                reason="boundary counterexample",
            )
        return self.request(
            f"bundles/{bundle.bundle_id}/decisions", payload, bundle.bundle_digest, "reviewer"
        )["state"]

    def normal(self):
        _, run_id = self.schedule("normal")
        bundle = self.ready(run_id)
        a, b = self.repo.list_attempts(run_id)
        overlap = max(a.started_at, b.started_at) < min(a.ended_at, b.ended_at)
        check(overlap == (self.policy == "policy-v2"), "unexpected worker overlap")
        check(self.decide(bundle, "accept") == RunState.MERGED, "local merge did not complete")
        snapshot = self.engine.vcs.read_snapshot(self.project, "main")
        check(
            git(self.source, "rev-parse", snapshot.base_sha + "^{tree}").decode().strip()
            == bundle.local_merge_tree_sha,
            "bare target tree mismatch",
        )
        return {"parallel": overlap, "merged": True}

    def repair(self):
        _, run_id = self.schedule("repair")
        first = self.ready(run_id)
        check(self.repo.get_run(run_id).budget_usage.repair_rounds_used == 1, "automatic repair")
        check(self.decide(first, "return") == RunState.REPAIR, "return failed")
        second = self.ready(run_id)
        check(
            first.bundle_digest != second.bundle_digest
            and not self.repo.get_bundle(first.bundle_id).valid,
            "old evidence not invalidated",
        )
        check(self.decide(second, "return") == RunState.BLOCKED, "repair cap not enforced")
        check(len(self.repo.list_attempts(run_id)) == 3, "unexpected additional attempt")
        return {"repairs": 2, "over_limit_blocked": True}

    def upstream(self):
        prior, original = self.schedule("upstream")
        dep, child = self.schedule("child", dep=prior)
        _, other = self.schedule("unrelated")
        check(self.engine.drive_run(child).state == RunState.RUNNING, "child did not wait")
        new, replacement = self.schedule("upstream", prior=prior)
        check(
            self.repo.get_run(child).state == RunState.BLOCKED
            and self.repo.get_run(original).state == RunState.CLOSED
            and self.repo.get_run(other).state == RunState.QUEUED,
            "wrong invalidation scope",
        )
        check(
            self.decide(self.ready(replacement), "accept") == RunState.MERGED,
            "replacement did not merge",
        )
        _, rebound = self.schedule("child", prior=dep, dep=new)
        self.ready(rebound)
        return {"downstream_rebound": True, "unrelated_unchanged": True}

    def drift(self):
        _, run_id = self.schedule("drift")
        old = self.ready(run_id)
        self.request(
            "plans/drift/draft",
            {"draft": self.draft("drift")},
            "stale",
            method="PATCH",
            expected=412,
        )
        base = old.quad.target_baseline
        new = (
            git(self.source, "commit-tree", base + "^{tree}", "-p", base, "-m", "target advanced")
            .decode()
            .strip()
        )
        self.engine.vcs.push_target_branch(self.project, "main", new)
        self.engine.notify_target_moved(project_id="lab", target_branch="main", new_base_sha=new)
        fresh = self.ready(run_id)
        check(
            not self.repo.get_bundle(old.bundle_id).valid
            and fresh.quad.target_baseline == new
            and old.bundle_digest != fresh.bundle_digest,
            "drift failed to invalidate evidence",
        )
        self.engine.vcs.required_check_pending = True
        try:
            check(
                self.decide(fresh, "accept") == RunState.ACCEPTED,
                "pending remote check lost acceptance",
            )
        finally:
            self.engine.vcs.required_check_pending = False
        check(
            self.engine.reconcile_run(run_id).state == RunState.MERGED
            and self.repo.get_run(run_id).active_bundle_id == fresh.bundle_id,
            "CI wait failed to resume accepted bundle",
        )
        revision = self.repo.get_revision(self.repo.get_run(run_id).revision_id)
        for fault in ("tests/check.py", ".git/hooks/post-checkout", "link", "unlisted"):
            with worktree(self.source, self.agent.state, new) as tree:
                source = tree.checkout()
                target = tree.root / fault
                if fault == "link":
                    target.symlink_to("../outside")
                else:
                    target.parent.mkdir(exist_ok=True, parents=True)
                    target.write_text("changed")
                try:
                    tree.capture(source, revision, ["src/"])
                except ProtectedPathViolationError:
                    continue
                raise InfraError("Accepted unsafe fixture mutation")
        return {
            "etag_conflict": 412,
            "reverified": True,
            "tamper_rejections": 4,
            "ci_resumed": True,
        }


def run_l1(seed: int = 42, policy: str = "policy-v1") -> dict:
    if policy not in ("policy-v1", "policy-v2"):
        raise ValidationError("L1 requires policy-v1 or policy-v2")
    scenarios = {}
    with tempfile.TemporaryDirectory(prefix="forgecruise-l1-") as directory:
        lab = Lab(Path(directory), seed, policy)
        try:
            runtime = lab.agent.preflight()
            with lab.client:
                for scenario in (lab.normal, lab.repair, lab.upstream, lab.drift):
                    start = time.monotonic()
                    try:
                        details = {"passed": True, **scenario()}
                    except (ForgeCruiseError, OSError, ValueError) as exc:
                        details = {"passed": False, "error": str(exc)}
                    scenarios[scenario.__name__] = {
                        **details,
                        "duration_ms": int((time.monotonic() - start) * 1000),
                    }
            metrics = lab.engine.compute_harness_metrics("lab")
            return {
                **metrics,
                "seed": seed,
                "policy": policy,
                "runtime": runtime,
                "scenarios": scenarios,
                "passed": all(s["passed"] for s in scenarios.values()),
            }
        finally:
            lab.repo.close()
