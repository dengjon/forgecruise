"""Port protocol abstractions (Clock, ArtifactStore, VCSProvider, AgentRunner, Verifier, Repo)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from forgecruise.models import (
    AcceptanceDecision,
    Approval,
    Attempt,
    Candidate,
    EvidenceBundle,
    ExceptionRecord,
    ExceptionRootCause,
    ExperimentRecord,
    HarnessEvent,
    MergeIntent,
    MergeTier,
    NormalizedVCSEvent,
    Plan,
    PlanRevision,
    Project,
    ReviewComment,
    Run,
    TaskGraph,
    TaskNode,
    VCSCapabilities,
    VCSSnapshot,
)


@runtime_checkable
class Clock(Protocol):
    """Time source abstraction (real wall clock or deterministic VirtualClock)."""

    def now(self) -> datetime: ...

    def monotonic_ms(self) -> int: ...


class SystemClock:
    """Default UTC wall clock."""

    def __init__(self) -> None:
        self._origin = datetime.now(UTC)

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic_ms(self) -> int:
        delta = datetime.now(UTC) - self._origin
        return int(delta.total_seconds() * 1000)


@runtime_checkable
class ArtifactStore(Protocol):
    """Content-addressed immutable SHA-256 object store (M7)."""

    def put(self, data: bytes, media_type: str = "application/octet-stream") -> str: ...

    def get(self, digest: str) -> bytes: ...

    def exists(self, digest: str) -> bool: ...

    def verify(self, digest: str) -> bool: ...

    def delete(self, digest: str) -> bool: ...

    def list_digests(self) -> list[str]: ...


@dataclass
class AgentExecutionResult:
    """Structured output returned by an AgentRunner for a single Attempt."""

    succeeded: bool
    session_id: str
    wall_ms: int
    tokens_used: int
    changed_paths: list[str] = field(default_factory=list)
    patch_bytes: bytes = b""
    symlinks: dict[str, str] = field(default_factory=dict)
    infra_failure: bool = False
    timed_out: bool = False
    error: str | None = None
    logs: list[str] = field(default_factory=list)


@runtime_checkable
class AgentRunner(Protocol):
    """M3 Agent port protocol (implemented by SimAgent in S0/S1 and CodexCLIAdapter in S2)."""

    adapter_name: str

    def plan(self, run: Run, revision: PlanRevision) -> TaskGraph: ...

    def start(
        self,
        run: Run,
        revision: PlanRevision,
        node: TaskNode,
        attempt: Attempt,
    ) -> AgentExecutionResult: ...

    def materialize(
        self,
        run: Run,
        rev: PlanRevision,
        attempts: list[Attempt],
        store: ArtifactStore,
        base_sha: str,
    ) -> tuple[bytes, str, str]: ...

    def inspect(self, attempt_id: str) -> dict[str, Any]: ...

    def stop(self, attempt_id: str) -> None: ...


@dataclass
class VerificationResult:
    """Result from M4 deterministic verifier (clean worktree tests)."""

    passed: bool
    verifier_version: str
    protected_paths_intact: bool
    test_log: bytes
    command_exit_codes: dict[str, int] = field(default_factory=dict)
    runtime_fingerprint: dict[str, str] = field(default_factory=dict)
    summary: str = ""
    failure_reason: str | None = None
    tokens_used: int = 0
    wall_ms: int = 0


@dataclass
class ReviewResult:
    """Result from M4 independent read-only reviewer session."""

    passed: bool
    reviewer_id: str
    reviewer_session_id: str
    blocking_findings: list[str] = field(default_factory=list)
    summary: str = ""
    review_log: bytes = b""
    tokens_used: int = 0
    wall_ms: int = 0


@runtime_checkable
class Verifier(Protocol):
    """M4 Independent review and deterministic verification port."""

    def verify(
        self,
        run: Run,
        revision: PlanRevision,
        candidate: Candidate,
        patch_bytes: bytes,
    ) -> VerificationResult: ...

    def review(
        self,
        run: Run,
        revision: PlanRevision,
        candidate: Candidate,
        patch_bytes: bytes,
        developer_sessions: set[str],
        developer_actors: set[str],
    ) -> ReviewResult: ...


@dataclass
class PublishCandidateResult:
    change_id: str
    branch_name: str
    head_sha: str
    base_sha: str
    remote_merge_tree_sha: str | None = None


@dataclass
class EnqueueResult:
    status: str  # confirmed | queued | pending_202 | rejected | unknown
    remote_handle: str | None = None
    merge_commit_sha: str | None = None
    actual_merge_tree_sha: str | None = None
    reason: str = ""
    # Adapter preflight only. No remote request or cached final result exists.
    deferred_ci: bool = False


@dataclass
class LookupResult:
    status: str  # merged | pending | not_executed | rejected | unknown
    remote_handle: str | None = None
    merge_commit_sha: str | None = None
    actual_merge_tree_sha: str | None = None
    current_base_sha: str | None = None
    reason: str = ""


@runtime_checkable
class VCSProvider(Protocol):
    """M6 unified 8-method Git hosting contract (docs/platforms.md)."""

    provider_name: str

    def capabilities(self, project: Project, target_branch: str) -> VCSCapabilities: ...

    def publish_candidate(
        self,
        *,
        idempotency_key: str,
        project: Project,
        run: Run,
        candidate: Candidate,
        patch_bytes: bytes,
    ) -> PublishCandidateResult: ...

    def lookup_publication(
        self, project: Project, candidate: Candidate, key: str
    ) -> PublishCandidateResult | None: ...

    def publish_summary(
        self,
        *,
        project: Project,
        change_id: str,
        summary_markdown: str,
    ) -> bool: ...

    def normalize(self, raw_event: dict[str, Any]) -> NormalizedVCSEvent: ...

    def read_snapshot(
        self,
        project: Project,
        target_branch: str,
        change_id: str | None = None,
    ) -> VCSSnapshot: ...

    def enqueue(
        self,
        *,
        idempotency_key: str,
        project: Project,
        intent: MergeIntent,
        merge_tier: MergeTier,
    ) -> EnqueueResult: ...

    def lookup(
        self,
        *,
        project: Project,
        intent: MergeIntent,
    ) -> LookupResult: ...

    def cancel(
        self,
        *,
        project: Project,
        intent: MergeIntent,
    ) -> bool: ...


@runtime_checkable
class StateRepository(Protocol):
    """M7 persistence contract (implemented by SQLiteRepository, extensible to PostgreSQL)."""

    def transaction(self) -> AbstractContextManager[None]: ...

    def execute(self, sql: str, params: tuple = ()) -> list: ...

    # Projects
    def save_project(self, project: Project) -> None: ...
    def get_project(self, project_id: str) -> Project | None: ...
    def list_projects(self) -> list[Project]: ...

    # Plans & drafts
    def save_plan(self, plan: Plan, *, expected_etag: str | None = None) -> Plan: ...
    def get_plan(self, plan_id: str) -> Plan | None: ...
    def list_plans(self, project_id: str | None = None) -> list[Plan]: ...

    # Comments
    def save_comment(self, comment: ReviewComment) -> None: ...
    def get_comment(self, comment_id: str) -> ReviewComment | None: ...
    def list_comments(self, plan_id: str) -> list[ReviewComment]: ...

    # Revisions & approvals
    def save_revision(self, revision: PlanRevision) -> None: ...
    def get_revision(self, revision_id: str) -> PlanRevision | None: ...
    def list_revisions(self, plan_id: str) -> list[PlanRevision]: ...
    def save_approval(self, approval: Approval) -> None: ...
    def list_approvals(self, revision_id: str) -> list[Approval]: ...

    # Runs, graphs, attempts
    def save_run(self, run: Run, *, expected_lease_epoch: int | None = None) -> None: ...
    def get_run(self, run_id: str) -> Run | None: ...
    def get_run_by_revision(self, revision_id: str) -> Run | None: ...
    def list_runs(self, project_id: str | None = None) -> list[Run]: ...
    def save_task_graph(self, graph: TaskGraph) -> None: ...
    def get_task_graph(self, run_id: str) -> TaskGraph | None: ...
    def save_attempt(
        self,
        attempt: Attempt,
        *,
        expected_lease_epoch: int | None = None,
    ) -> None: ...
    def get_attempt(self, attempt_id: str) -> Attempt | None: ...
    def list_attempts(self, run_id: str) -> list[Attempt]: ...

    # Budget ledger (idempotent on attempt_id + seq)
    def record_budget_entry(
        self,
        *,
        run_id: str,
        attempt_id: str,
        seq: int,
        repair_rounds_delta: int = 0,
        infra_retries_delta: int = 0,
        wall_ms_delta: int = 0,
        tokens_delta: int = 0,
        cost_amount_delta: float = 0.0,
        recorded_at: datetime,
    ) -> bool: ...

    # Candidates, bundles, decisions, merge intents
    def save_candidate(self, candidate: Candidate) -> None: ...
    def get_candidate(self, candidate_id: str) -> Candidate | None: ...
    def list_candidates(self, run_id: str) -> list[Candidate]: ...
    def save_bundle(self, bundle: EvidenceBundle) -> None: ...
    def get_bundle(self, bundle_id: str) -> EvidenceBundle | None: ...
    def list_bundles(self, run_id: str | None = None) -> list[EvidenceBundle]: ...
    def save_decision(self, decision: AcceptanceDecision) -> None: ...
    def list_decisions(self, bundle_id: str) -> list[AcceptanceDecision]: ...
    def save_merge_intent(self, intent: MergeIntent) -> None: ...
    def get_merge_intent(self, intent_id: str) -> MergeIntent | None: ...
    def get_merge_intent_by_key(self, idempotency_key: str) -> MergeIntent | None: ...
    def list_merge_intents(self, run_id: str) -> list[MergeIntent]: ...

    # Exceptions (deduplicated active by project_id + root_cause + scope_key)
    def upsert_open_exception(self, exc: ExceptionRecord) -> ExceptionRecord: ...
    def save_exception(self, exc: ExceptionRecord) -> None: ...
    def get_exception(self, exception_id: str) -> ExceptionRecord | None: ...
    def find_open_exception(
        self,
        project_id: str,
        root_cause: ExceptionRootCause,
        scope_key: str,
    ) -> ExceptionRecord | None: ...
    def list_exceptions(
        self,
        project_id: str | None = None,
        run_id: str | None = None,
    ) -> list[ExceptionRecord]: ...

    # Outbox events
    def append_event(self, event: HarnessEvent) -> HarnessEvent: ...
    def list_events(
        self,
        *,
        after_seq: int = 0,
        project_id: str | None = None,
        aggregate_id: str | None = None,
        limit: int = 1000,
    ) -> list[HarnessEvent]: ...
    def latest_event_seq(self) -> int: ...

    # HTTP / command idempotency
    def get_idempotency_record(
        self,
        project_id: str,
        actor: str,
        operation: str,
        idempotency_key: str,
    ) -> tuple[str, int, dict[str, Any]] | None: ...
    def save_idempotency_record(
        self,
        project_id: str,
        actor: str,
        operation: str,
        idempotency_key: str,
        request_digest: str,
        status_code: int,
        response_body: dict[str, Any],
        created_at: datetime,
    ) -> None: ...

    # Experiments
    def save_experiment(self, experiment: ExperimentRecord) -> None: ...
    def get_experiment(self, experiment_id: str) -> ExperimentRecord | None: ...
    def list_experiments(self, project_id: str | None = None) -> list[ExperimentRecord]: ...

    # Iterate schema migrations
    def schema_version(self) -> int: ...

    def close(self) -> None: ...


def iter_events_since(
    repo: StateRepository,
    after_seq: int,
    *,
    project_id: str | None = None,
    aggregate_id: str | None = None,
) -> Iterator[HarnessEvent]:
    yield from repo.list_events(
        after_seq=after_seq,
        project_id=project_id,
        aggregate_id=aggregate_id,
    )
