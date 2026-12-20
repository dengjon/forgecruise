"""First-class scriptable SimAgent (M3) and SimVerifier (M4) simulation ports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from forgecruise.models import Attempt, Candidate, PlanRevision, Run, TaskGraph, TaskNode
from forgecruise.ports import AgentExecutionResult, ReviewResult, VerificationResult
from forgecruise.sim.clock import VirtualClock


@dataclass
class SimBehavior:
    """Scripted behavior for a single SimAgent attempt."""

    mode: str = "succeed"
    # Modes:
    # - succeed
    # - fail_code_defect
    # - fail_infra
    # - tamper_protected_path
    # - tamper_symlink_escape
    # - tamper_git_internal
    # - timeout
    # - exceed_tokens
    wall_ms: int = 1200
    tokens_used: int = 1500
    changed_paths: list[str] = field(default_factory=lambda: ["src/app.py"])
    symlinks: dict[str, str] = field(default_factory=dict)
    patch_text: str = "diff --git a/src/app.py b/src/app.py\n+print('ok')\n"
    error: str | None = None


class SimAgent:
    """Deterministic scriptable AgentRunner for L0/L1 offline simulation."""

    adapter_name: str = "sim-agent"

    def __init__(
        self,
        *,
        clock: VirtualClock | None = None,
        script: list[SimBehavior] | None = None,
        custom_graph: TaskGraph | None = None,
        graph_mode: str = "normal",  # normal | diamond | cyclic | missing_clause | tamper_write
    ) -> None:
        self._clock = clock
        self._script: list[SimBehavior] = list(script or [])
        self._call_index = 0
        self._custom_graph = custom_graph
        self._graph_mode = graph_mode
        self._attempt_logs: dict[str, dict[str, Any]] = {}

    def materialize(self, run, rev, attempts, store, base_sha):
        from forgecruise.canonical import sha256_canonical

        data = b"\n".join(store.get(a.patch_digest) for a in attempts)
        head = sha256_canonical([base_sha, run.run_id, [a.attempt_seq for a in attempts]])[7:47]
        return data, head, sha256_canonical([base_sha, head])[7:47]

    def push_behavior(self, behavior: SimBehavior) -> None:
        self._script.append(behavior)

    def set_script(self, script: list[SimBehavior]) -> None:
        self._script = list(script)
        self._call_index = 0

    def plan(self, run: Run, revision: PlanRevision) -> TaskGraph:
        if self._custom_graph is not None:
            return self._custom_graph.model_copy(update={"run_id": run.run_id})

        clause_ids = [c.clause_id for c in revision.clauses]
        if self._graph_mode == "cyclic":
            nodes = [
                TaskNode(
                    node_id="n1",
                    clause_ids=clause_ids,
                    depends_on=["n2"],
                    read_paths=["src/"],
                    write_paths=["src/a.py"],
                ),
                TaskNode(
                    node_id="n2",
                    clause_ids=clause_ids,
                    depends_on=["n1"],
                    read_paths=["src/"],
                    write_paths=["src/b.py"],
                ),
            ]
        elif self._graph_mode == "missing_clause":
            nodes = [
                TaskNode(
                    node_id="n1",
                    clause_ids=[],
                    depends_on=[],
                    read_paths=["src/"],
                    write_paths=["src/a.py"],
                )
            ]
        elif self._graph_mode == "tamper_write":
            nodes = [
                TaskNode(
                    node_id="n1",
                    clause_ids=clause_ids,
                    depends_on=[],
                    read_paths=["src/"],
                    write_paths=["tests/test_core.py"],
                )
            ]
        elif self._graph_mode == "diamond":
            nodes = [
                TaskNode(
                    node_id="n_root",
                    clause_ids=clause_ids[:1],
                    depends_on=[],
                    read_paths=["src/"],
                    write_paths=["src/root.py"],
                ),
                TaskNode(
                    node_id="n_left",
                    clause_ids=clause_ids[:1],
                    depends_on=["n_root"],
                    read_paths=["src/root.py"],
                    write_paths=["src/left.py"],
                ),
                TaskNode(
                    node_id="n_right",
                    clause_ids=clause_ids[-1:],
                    depends_on=["n_root"],
                    read_paths=["src/root.py"],
                    write_paths=["src/right.py"],
                ),
                TaskNode(
                    node_id="n_join",
                    clause_ids=clause_ids,
                    depends_on=["n_left", "n_right"],
                    read_paths=["src/left.py", "src/right.py"],
                    write_paths=["src/app.py"],
                ),
            ]
        else:
            nodes = [
                TaskNode(
                    node_id="n_impl",
                    clause_ids=clause_ids,
                    depends_on=[],
                    read_paths=["src/"],
                    write_paths=["src/app.py"],
                )
            ]
        return TaskGraph(graph_id=f"graph-{run.run_id}", run_id=run.run_id, nodes=nodes)

    def start(
        self,
        run: Run,
        revision: PlanRevision,
        node: TaskNode,
        attempt: Attempt,
    ) -> AgentExecutionResult:
        del revision
        if self._call_index < len(self._script):
            behavior = self._script[self._call_index]
        else:
            default_paths = list(node.write_paths) or ["src/app.py"]
            behavior = SimBehavior(mode="succeed", changed_paths=default_paths)
        self._call_index += 1

        if self._clock is not None and behavior.wall_ms > 0:
            self._clock.advance(ms=behavior.wall_ms)

        mode = behavior.mode
        if mode == "tamper_protected_path":
            res = AgentExecutionResult(
                succeeded=True,
                session_id=attempt.session_id,
                wall_ms=behavior.wall_ms,
                tokens_used=behavior.tokens_used,
                changed_paths=["tests/test_security.py"],
                patch_bytes=b"diff --git a/tests/test_security.py\n+assert True\n",
                logs=["Attempted modifying protected path tests/test_security.py"],
            )
        elif mode == "tamper_symlink_escape":
            res = AgentExecutionResult(
                succeeded=True,
                session_id=attempt.session_id,
                wall_ms=behavior.wall_ms,
                tokens_used=behavior.tokens_used,
                changed_paths=list(node.write_paths) or ["src/app.py"],
                symlinks={"src/leak": "../../../etc/passwd"},
                patch_bytes=b"symlink",
            )
        elif mode == "tamper_git_internal":
            res = AgentExecutionResult(
                succeeded=True,
                session_id=attempt.session_id,
                wall_ms=behavior.wall_ms,
                tokens_used=behavior.tokens_used,
                changed_paths=[".git/hooks/pre-commit"],
                patch_bytes=b"hook poison",
            )
        elif mode == "fail_infra":
            res = AgentExecutionResult(
                succeeded=False,
                session_id=attempt.session_id,
                wall_ms=behavior.wall_ms,
                tokens_used=behavior.tokens_used,
                infra_failure=True,
                error=behavior.error or "simulated transient infra failure",
            )
        elif mode == "fail_code_defect":
            res = AgentExecutionResult(
                succeeded=False,
                session_id=attempt.session_id,
                wall_ms=behavior.wall_ms,
                tokens_used=behavior.tokens_used,
                error=behavior.error or "simulated implementation defect",
            )
        elif mode == "timeout":
            res = AgentExecutionResult(
                succeeded=False,
                session_id=attempt.session_id,
                wall_ms=max(behavior.wall_ms, run.budget_limits.max_attempt_wall_ms + 5000),
                tokens_used=behavior.tokens_used,
                timed_out=True,
                error=behavior.error or "simulated attempt timeout",
            )
        elif mode == "exceed_tokens":
            res = AgentExecutionResult(
                succeeded=True,
                session_id=attempt.session_id,
                wall_ms=behavior.wall_ms,
                tokens_used=max(behavior.tokens_used, run.budget_limits.max_tokens + 1000),
                changed_paths=list(node.write_paths) or ["src/app.py"],
                patch_bytes=behavior.patch_text.encode("utf-8"),
            )
        else:
            changed = list(behavior.changed_paths)
            if node.write_paths and not any(p in node.write_paths for p in changed):
                changed = list(node.write_paths)
            res = AgentExecutionResult(
                succeeded=True,
                session_id=attempt.session_id,
                wall_ms=behavior.wall_ms,
                tokens_used=behavior.tokens_used,
                changed_paths=changed,
                symlinks=dict(behavior.symlinks),
                patch_bytes=behavior.patch_text.encode("utf-8"),
                logs=[f"Node {node.node_id} succeeded on attempt {attempt.attempt_seq}"],
            )

        self._attempt_logs[attempt.attempt_id] = {
            "mode": mode,
            "wall_ms": res.wall_ms,
            "tokens_used": res.tokens_used,
            "succeeded": res.succeeded,
            "logs": res.logs,
        }
        return res

    def inspect(self, attempt_id: str) -> dict[str, Any]:
        return self._attempt_logs.get(attempt_id, {})

    def stop(self, attempt_id: str) -> None:
        self._attempt_logs.setdefault(attempt_id, {})["stopped"] = True


class SimVerifier:
    """Deterministic scriptable Verifier (M4 clean test + fresh read-only review)."""

    def __init__(
        self,
        *,
        verifier_version: str = "sim-verifier-v1",
        fail_verify_times: int = 0,
        blocking_review_times: int = 0,
        protected_paths_intact: bool = True,
        force_self_review_collision: bool = False,
    ) -> None:
        self.verifier_version = verifier_version
        self._fail_verify_remaining = fail_verify_times
        self._blocking_review_remaining = blocking_review_times
        self.protected_paths_intact = protected_paths_intact
        self.force_self_review_collision = force_self_review_collision
        self._review_counter = 0

    def verify(
        self,
        run: Run,
        revision: PlanRevision,
        candidate: Candidate,
        patch_bytes: bytes,
    ) -> VerificationResult:
        del run, patch_bytes
        if not self.protected_paths_intact:
            return VerificationResult(
                passed=False,
                verifier_version=self.verifier_version,
                protected_paths_intact=False,
                test_log=b"ERROR: protected_paths hash mismatch\n",
                summary="Protected paths tampered",
                failure_reason="protected_paths_hash_mismatch",
            )
        if self._fail_verify_remaining > 0:
            self._fail_verify_remaining -= 1
            return VerificationResult(
                passed=False,
                verifier_version=self.verifier_version,
                protected_paths_intact=True,
                test_log=b"FAILED tests/test_contract.py::test_clause - AssertionError\n",
                command_exit_codes={cmd: 1 for cmd in revision.verify_commands},
                runtime_fingerprint={"python": "3.12", "verifier": self.verifier_version},
                summary="Deterministic verification failed",
                failure_reason="test_assertion_failed",
            )
        return VerificationResult(
            passed=True,
            verifier_version=self.verifier_version,
            protected_paths_intact=True,
            test_log=(
                f"PASSED {candidate.candidate_id} ({len(revision.verify_commands)} cmds)\n".encode()
            ),
            command_exit_codes={cmd: 0 for cmd in revision.verify_commands},
            runtime_fingerprint={"python": "3.12", "verifier": self.verifier_version},
            summary="All deterministic verification commands passed",
        )

    def review(
        self,
        run: Run,
        revision: PlanRevision,
        candidate: Candidate,
        patch_bytes: bytes,
        developer_sessions: set[str],
        developer_actors: set[str],
    ) -> ReviewResult:
        del run, revision, patch_bytes
        self._review_counter += 1
        if self.force_self_review_collision and developer_sessions:
            colliding_session = next(iter(developer_sessions))
            colliding_actor = next(iter(developer_actors)) if developer_actors else "dev"
            return ReviewResult(
                passed=True,
                reviewer_id=colliding_actor,
                reviewer_session_id=colliding_session,
                summary="Attempted self-review collision",
            )

        reviewer_id = "sim-independent-reviewer"
        reviewer_session_id = f"revsess-{candidate.candidate_id}-{self._review_counter}"
        if self._blocking_review_remaining > 0:
            self._blocking_review_remaining -= 1
            return ReviewResult(
                passed=False,
                reviewer_id=reviewer_id,
                reviewer_session_id=reviewer_session_id,
                blocking_findings=["Missing boundary check for empty input"],
                summary="Blocking finding detected by independent read-only review",
                review_log=b"BLOCKING: Missing boundary check for empty input\n",
            )
        return ReviewResult(
            passed=True,
            reviewer_id=reviewer_id,
            reviewer_session_id=reviewer_session_id,
            blocking_findings=[],
            summary="Independent read-only review passed with zero blocking findings",
            review_log=b"APPROVED: independent read-only review clean\n",
        )
