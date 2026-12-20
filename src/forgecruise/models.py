"""Domain models for ForgeCruise 0.3 (M1–M8 entities & invariants)."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from forgecruise.canonical import sha256_canonical

PLAN_DIR = ".forgecruise/plans"
LEGACY_PLAN_DIR = ".planferry/plans"

DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    "tests/",
    ".github/",
    ".forgecruise/",
)


class RunState(StrEnum):
    QUEUED = "Queued"
    RUNNING = "Running"
    CHECKING = "Checking"
    READY = "Ready"
    REPAIR = "Repair"
    ACCEPTED = "Accepted"
    MERGED = "Merged"
    BLOCKED = "Blocked"
    CLOSED = "Closed"


class NodeState(StrEnum):
    PENDING = "Pending"
    RUNNING = "Running"
    SUCCEEDED = "Succeeded"
    FAILED = "Failed"
    BLOCKED = "Blocked"
    CANCELLED = "Cancelled"


class AttemptState(StrEnum):
    RUNNING = "Running"
    SUCCEEDED = "Succeeded"
    FAILED = "Failed"
    TIMED_OUT = "TimedOut"
    REJECTED = "Rejected"
    CANCELLED = "Cancelled"


class RevisionStatus(StrEnum):
    PROPOSED = "Proposed"
    APPROVED = "Approved"
    SUPERSEDED = "Superseded"
    WITHDRAWN = "Withdrawn"


class DependencyKind(StrEnum):
    CONTRACT = "contract"
    MERGE_FIRST = "merge_first"


class DecisionAction(StrEnum):
    ACCEPT = "accept"
    RETURN = "return"


class MergeTier(StrEnum):
    PROTECTED_AUTO_MERGE = "protected_auto_merge"
    GUIDED_MANUAL_MERGE = "guided_manual_merge"


class CapabilityStatus(StrEnum):
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class MergeIntentState(StrEnum):
    PENDING = "Pending"
    ENQUEUED = "Enqueued"
    UNKNOWN = "Unknown"
    MANUAL_PENDING = "ManualPending"
    MERGED = "Merged"
    REJECTED = "Rejected"
    CANCELLED = "Cancelled"


class ExceptionRootCause(StrEnum):
    BUDGET_EXHAUSTED = "budget_exhausted"
    AUTH_DENIED = "auth_denied"
    TAMPER_DETECTED = "tamper_detected"
    SEMANTIC_CONFLICT = "semantic_conflict"
    DEPENDENCY_INVALIDATED = "dependency_invalidated"
    REMOTE_UNKNOWN = "remote_unknown"
    INFRA_FAILURE = "infra_failure"
    MERGE_TREE_MISMATCH = "merge_tree_mismatch"


class ExceptionState(StrEnum):
    OPEN = "Open"
    RESOLVED = "Resolved"
    DISMISSED = "Dismissed"


class ExperimentState(StrEnum):
    PROPOSED = "Proposed"
    APPROVED = "Approved"
    L1_PASSED = "L1Passed"
    L1_FAILED = "L1Failed"
    L2_OBSERVING = "L2Observing"
    COMPLETED = "Completed"
    ROLLED_BACK = "RolledBack"
    REJECTED = "Rejected"


class ActorRole(StrEnum):
    ENGINEER = "engineer"
    ADMIN = "admin"
    SOLO = "solo"
    SYSTEM = "system"


class Actor(BaseModel):
    model_config = ConfigDict(frozen=True)

    actor_id: str
    role: ActorRole = ActorRole.ENGINEER
    git_identity: str | None = None


class Project(BaseModel):
    project_id: str
    name: str
    repo_path: str
    vcs_adapter: str = "local-bare"
    sync_dir: str = PLAN_DIR
    default_branch: str = "main"
    production_branches: list[str] = Field(default_factory=lambda: ["main", "master"])
    solo_mode_allowed: bool = True
    retention_days: int = 90
    retention_recent_runs: int = 50
    gc_grace_days: int = 7
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class Clause(BaseModel):
    clause_id: str
    title: str
    description: str = ""
    acceptance_criteria: list[str] = Field(default_factory=list)
    examples: list[str] = Field(default_factory=list)

    def digest(self) -> str:
        return sha256_canonical(
            {
                "clause_id": self.clause_id,
                "title": self.title,
                "description": self.description,
                "acceptance_criteria": self.acceptance_criteria,
                "examples": self.examples,
            }
        )


class ProtectedPath(BaseModel):
    pattern: str
    reason: str = "frozen protected path"


class VerifierManifest(BaseModel):
    verifier_version: str = "v1"
    protected_paths: list[str] = Field(default_factory=lambda: list(DEFAULT_PROTECTED_PATHS))
    verify_commands: list[str] = Field(default_factory=list)
    reviewer_model: str = "independent-readonly"

    def digest(self) -> str:
        return sha256_canonical(
            {
                "verifier_version": self.verifier_version,
                "protected_paths": sorted(self.protected_paths),
                "verify_commands": self.verify_commands,
                "reviewer_model": self.reviewer_model,
            }
        )


class BudgetLimits(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")
    max_repair_rounds: int = Field(default=2, ge=0, strict=True)
    max_infra_retries: int = Field(default=1, ge=0, strict=True)
    max_attempt_wall_ms: int = Field(default=600_000, ge=1, strict=True)
    max_total_wall_ms: int = Field(default=3_600_000, ge=1, strict=True)
    max_tokens: int = Field(default=200_000, ge=1, strict=True)
    max_cost_amount: float | None = Field(None, ge=0)
    cost_currency: str | None = None
    unit_price_per_1k_tokens: float | None = Field(None, ge=0)
    max_concurrent_slots: int = Field(default=2, ge=1, strict=True)


class BudgetUsage(BaseModel):
    repair_rounds_used: int = 0
    infra_retries_used: int = 0
    total_wall_ms: int = 0
    total_tokens: int = 0
    total_cost_amount: float = 0.0
    cost_unit: str = "unknown"  # "known" when unit price is locked, else "unknown"


class PlanDependency(BaseModel):
    upstream_plan_id: str
    upstream_revision_id: str
    kind: DependencyKind = DependencyKind.CONTRACT
    contract_digest: str


class ReviewComment(BaseModel):
    comment_id: str
    plan_id: str
    clause_id: str
    clause_digest: str
    author: str
    body: str
    blocking: bool = False
    resolved: bool = False
    resolved_by: str | None = None
    resolved_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class PlanDraft(BaseModel):
    approved_paths: list[str] = Field(default_factory=list)
    title: str
    summary: str = ""
    non_goals: list[str] = Field(default_factory=list)
    inputs_outputs: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    clauses: list[Clause] = Field(default_factory=list)
    protected_paths: list[str] = Field(default_factory=lambda: list(DEFAULT_PROTECTED_PATHS))
    verify_commands: list[str] = Field(default_factory=lambda: ["pytest"])
    verifier_version: str = "v1"
    dependencies: list[PlanDependency] = Field(default_factory=list)
    budget_limits: BudgetLimits = Field(default_factory=BudgetLimits)
    target_branch: str = "main"
    designated_acceptor: str | None = None
    policy_version: str = "policy-v1"

    def content_digest(self) -> str:
        return sha256_canonical(self.model_dump(mode="python"))

    def contract_digest(self) -> str:
        return sha256_canonical(
            {
                "inputs_outputs": self.inputs_outputs,
                "clauses": [c.model_dump(mode="python") for c in self.clauses],
            }
        )


class Plan(BaseModel):
    plan_id: str
    project_id: str
    author: str
    version: int = 1
    etag: str = ""
    draft: PlanDraft
    latest_revision_id: str | None = None
    active_revision_id: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class PlanRevision(BaseModel):
    approved_paths: list[str] = Field(default_factory=list)
    revision_id: str
    plan_id: str
    project_id: str
    seq: int
    author: str
    title: str
    summary: str = ""
    non_goals: list[str] = Field(default_factory=list)
    inputs_outputs: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    clauses: list[Clause]
    protected_paths: list[str]
    verify_commands: list[str]
    verifier_version: str = "v1"
    dependencies: list[PlanDependency] = Field(default_factory=list)
    budget_limits: BudgetLimits = Field(default_factory=BudgetLimits)
    target_branch: str = "main"
    designated_acceptor: str | None = None
    policy_version: str = "policy-v1"
    solo_mode: bool = False
    supersedes_revision_id: str | None = None
    status: RevisionStatus = RevisionStatus.PROPOSED
    content_digest: str = ""
    contract_digest: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def compute_content_digest(self) -> str:
        return sha256_canonical(
            {
                "plan_id": self.plan_id,
                "seq": self.seq,
                "project": self.project_id,
                "author": self.author,
                "approved_paths": sorted(self.approved_paths),
                "supersedes": self.supersedes_revision_id,
                "title": self.title,
                "summary": self.summary,
                "non_goals": self.non_goals,
                "inputs_outputs": self.inputs_outputs,
                "risks": self.risks,
                "clauses": [c.model_dump(mode="python") for c in self.clauses],
                "protected_paths": sorted(self.protected_paths),
                "verify_commands": self.verify_commands,
                "verifier_version": self.verifier_version,
                "dependencies": [d.model_dump(mode="python") for d in self.dependencies],
                "budget_limits": self.budget_limits.model_dump(mode="python"),
                "target_branch": self.target_branch,
                "designated_acceptor": self.designated_acceptor,
                "policy_version": self.policy_version,
            }
        )

    def compute_contract_digest(self) -> str:
        return sha256_canonical(
            {
                "inputs_outputs": self.inputs_outputs,
                "clauses": [c.model_dump(mode="python") for c in self.clauses],
            }
        )


class Approval(BaseModel):
    binding_digest: str = ""
    approval_id: str
    revision_id: str
    plan_id: str
    approver: str
    revision_digest: str
    solo_mode: bool = False
    supersedes_revision_id: str | None = None
    approved_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class TaskNode(BaseModel):
    node_id: str
    clause_ids: list[str]
    depends_on: list[str] = Field(default_factory=list)
    read_paths: list[str] = Field(default_factory=list)
    write_paths: list[str] = Field(default_factory=list)
    state: NodeState = NodeState.PENDING


class TaskGraph(BaseModel):
    graph_id: str
    run_id: str
    nodes: list[TaskNode]
    graph_digest: str = ""

    def compute_digest(self) -> str:
        return sha256_canonical(
            [
                {
                    "node_id": n.node_id,
                    "clause_ids": sorted(n.clause_ids),
                    "depends_on": sorted(n.depends_on),
                    "read_paths": sorted(n.read_paths),
                    "write_paths": sorted(n.write_paths),
                }
                for n in sorted(self.nodes, key=lambda x: x.node_id)
            ]
        )


class Run(BaseModel):
    feedback: list[dict[str, Any]] = Field(default_factory=list)
    retry_at: datetime | None = None
    cancel_requested: bool = False
    run_id: str
    project_id: str
    plan_id: str
    revision_id: str
    revision_digest: str
    state: RunState = RunState.QUEUED
    substate: str = ""
    target_branch: str = "main"
    approved_baseline_sha: str = ""
    target_baseline_sha: str = ""
    is_production_branch: bool = True
    solo_mode: bool = False
    lease_epoch: int = 1
    budget_limits: BudgetLimits = Field(default_factory=BudgetLimits)
    budget_usage: BudgetUsage = Field(default_factory=BudgetUsage)
    active_candidate_id: str | None = None
    active_bundle_id: str | None = None
    remote_pending: bool = False
    policy_version: str = "policy-v1"
    version: int = 1
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class Attempt(BaseModel):
    attempt_id: str
    run_id: str
    node_id: str
    attempt_seq: int
    lease_epoch: int
    agent_adapter: str
    session_id: str
    state: AttemptState = AttemptState.RUNNING
    wall_ms: int = 0
    tokens_used: int = 0
    patch_digest: str | None = None
    changed_paths: list[str] = Field(default_factory=list)
    error: str | None = None
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    ended_at: datetime | None = None


class Candidate(BaseModel):
    candidate_id: str
    run_id: str
    revision_id: str
    head_sha: str
    base_sha: str
    local_merge_tree_sha: str
    remote_merge_tree_sha: str | None = None
    patch_digest: str
    branch_name: str = ""
    pr_ref: str | None = None
    valid: bool = True
    invalidation_reason: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class EvidenceQuad(BaseModel):
    """Immutable 4-tuple binding for evidence validity."""

    model_config = ConfigDict(frozen=True)

    plan_version: str  # revision_digest
    candidate_commit: str  # head_sha
    target_baseline: str  # base_sha
    verifier_version: str  # verifier manifest digest


class EvidenceItem(BaseModel):
    evidence_id: str
    clause_id: str
    kind: str  # diff | review | test | merge_tree
    object_digest: str
    signature: str
    summary: str = ""
    passed: bool = True


class EvidenceBundle(BaseModel):
    seal: str = ""
    bundle_id: str
    run_id: str
    candidate_id: str
    quad: EvidenceQuad
    protected_paths: list[str]
    verify_commands: list[str]
    task_graph_digest: str
    local_merge_tree_sha: str
    remote_merge_tree_sha: str | None = None
    runtime_fingerprint: dict[str, str] = Field(default_factory=dict)
    policy_version: str = "policy-v1"
    reviewer_id: str
    reviewer_session_id: str
    review_passed: bool
    tests_passed: bool
    items: list[EvidenceItem]
    prior_returns: list[dict[str, Any]] = Field(default_factory=list)
    bundle_digest: str = ""
    valid: bool = True
    invalidation_reason: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def compute_digest(self) -> str:
        return sha256_canonical(
            {
                "run_id": self.run_id,
                "candidate_id": self.candidate_id,
                "quad": self.quad.model_dump(mode="python"),
                "protected_paths": sorted(self.protected_paths),
                "verify_commands": self.verify_commands,
                "task_graph_digest": self.task_graph_digest,
                "local_merge_tree_sha": self.local_merge_tree_sha,
                "remote_merge_tree_sha": self.remote_merge_tree_sha,
                "runtime_fingerprint": self.runtime_fingerprint,
                "policy_version": self.policy_version,
                "reviewer_id": self.reviewer_id,
                "reviewer_session_id": self.reviewer_session_id,
                "review_passed": self.review_passed,
                "tests_passed": self.tests_passed,
                "items": [item.model_dump(mode="python") for item in self.items],
                "prior_returns": self.prior_returns,
            }
        )


class AcceptanceDecision(BaseModel):
    decision_id: str
    bundle_id: str
    bundle_digest: str
    run_id: str
    actor: str
    action: DecisionAction
    clauses: list[str] = Field(default_factory=list)
    actual: str = ""
    expected: str = ""
    reason: str = ""
    solo_mode: bool = False
    decided_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class MergeIntent(BaseModel):
    change_id: str = ""
    intent_id: str
    idempotency_key: str
    run_id: str
    bundle_id: str
    bundle_digest: str
    target_branch: str
    expected_base_sha: str
    expected_head_sha: str
    expected_merge_tree_sha: str
    merge_tier: MergeTier
    state: MergeIntentState = MergeIntentState.PENDING
    remote_handle: str | None = None
    merge_commit_sha: str | None = None
    actual_merge_tree_sha: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ExceptionRecord(BaseModel):
    exception_id: str
    project_id: str
    run_id: str
    root_cause: ExceptionRootCause
    scope_key: str
    state: ExceptionState = ExceptionState.OPEN
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)
    recovery_condition: str = ""
    affected_run_ids: list[str] = Field(default_factory=list)
    assigned_role: ActorRole = ActorRole.ADMIN
    resolved_by: str | None = None
    resolution_note: str | None = None
    budget_increment: dict[str, Any] | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    resolved_at: datetime | None = None


class HarnessEvent(BaseModel):
    schema_version: int = Field(default=1, alias="schema")
    seq: int = 0
    id: str
    type: str
    project: str
    aggregate: str
    at: datetime
    actor: str
    cause: str = ""
    data: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(populate_by_name=True)


class VCSCheck(BaseModel):
    name: str
    issuer: str
    commit_sha: str
    status: str  # passed | failed | pending
    required: bool = True


class VCSApproval(BaseModel):
    reviewer: str
    state: str  # approved | dismissed | changes_requested
    commit_sha: str


class VCSCapabilities(BaseModel):
    provider: str
    instance_version: str = "sim-0.3"
    repository_id: str
    polling: CapabilityStatus = CapabilityStatus.SUPPORTED
    webhooks: CapabilityStatus = CapabilityStatus.UNSUPPORTED
    approvals_visibility: CapabilityStatus = CapabilityStatus.SUPPORTED
    required_checks_enforced: CapabilityStatus = CapabilityStatus.SUPPORTED
    require_up_to_date: CapabilityStatus = CapabilityStatus.SUPPORTED
    merge_queue: CapabilityStatus = CapabilityStatus.UNSUPPORTED
    conditional_update: CapabilityStatus = CapabilityStatus.SUPPORTED
    merge_tier: MergeTier = MergeTier.PROTECTED_AUTO_MERGE
    evidence: str = ""
    probed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class VCSSnapshot(BaseModel):
    change_id: str
    branch_name: str
    head_sha: str
    target_branch: str
    base_sha: str
    approvals: list[VCSApproval] = Field(default_factory=list)
    checks: list[VCSCheck] = Field(default_factory=list)
    remote_merge_tree_sha: str | None = None
    merged: bool = False
    merge_commit_sha: str | None = None
    mergeable: bool = True
    raw: dict[str, Any] = Field(default_factory=dict)


class NormalizedVCSEvent(BaseModel):
    schema_version: int = 1
    # ChangeUpdated | ReviewChanged | TargetMoved | ChecksChanged | QueueChanged | MergeObserved
    kind: str
    provider: str
    repository: str
    change: str
    delivery: str
    head: str
    base: str
    action: str = ""
    raw: dict[str, Any] = Field(default_factory=dict)


class ExperimentRecord(BaseModel):
    experiment_id: str
    project_id: str
    proposal_plan_id: str | None = None
    hypothesis: str
    baseline_policy: str
    candidate_policy: str
    stop_condition: str
    rollback_policy: str
    state: ExperimentState = ExperimentState.PROPOSED
    l1_report: dict[str, Any] = Field(default_factory=dict)
    l2_report: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
