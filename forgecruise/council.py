"""Shared control-plane multi-seat blind Council review core for engine and local CLI."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, cast

from forgecruise.config import ProjectConfig, RunnerKind
from forgecruise.detect import RunnerCapabilities, probe_runner_capabilities
from forgecruise.models import (
    DiffManifestEntry,
    FindingDisposition,
    ReasoningEffort,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    SkepticExecutionSummary,
    SpecContract,
    SpecKind,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import redact_text
from forgecruise.runners._protocol import (
    ModelUnavailableError,
    RunnerTimeoutError,
    RunnerUnavailableError,
    TransientRunnerError,
    is_executable_missing_or_unexecutable,
)
from forgecruise.runners.antigravity import AntigravityRunner
from forgecruise.runners.codex import CodexRunner
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore, SpecValidationError
from forgecruise.workspace import combine_stop_events, resolve_subprocess_stop_event

MIN_COUNCIL_SEATS = 1
MAX_COUNCIL_SEATS = 5
DEFAULT_COUNCIL_SEATS = 3

HEADLESS_PEER_KINDS: frozenset[str] = frozenset(
    {RunnerKind.ANTIGRAVITY.value, RunnerKind.CODEX.value}
)
UnavailableSeatPolicy = Literal["peer_runner", "fail_closed"]

DEFAULT_MODEL_RETRY_DELAYS: tuple[float, ...] = (5.0,)
DEFAULT_TRANSIENT_RETRY_DELAYS: tuple[float, ...] = (5.0, 10.0)
MAX_ATTEMPTS_PER_BOUND_TARGET: int = 3
_SEMAPHORE_POLL_SEC: float = 0.05

_MAX_PR_BODY_IN_PROMPT_CHARS = 16_000

_PROMOTE_TITLE_RE = re.compile(r"^(PROMOTE-(?:[A-Z0-9]{2,8}-)?\d{3,}):")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_BLOCKQUOTE_RE = re.compile(r"^ {0,3}>")
_SUMMARY_PROMOTION_RE = re.compile(r"\*\*Promotion:\*\*\s*`([^`\n]+)`\s*->\s*`([^`\n]+)`")
_SUMMARY_SPEC_RE = re.compile(r"\*\*Spec:\*\*\s*`([^`\n]+)`")


class CouncilVerdict(StrEnum):
    """Merge-readiness verdict aligned with `FindingSeverity.blocks_merge`."""

    DO_NOT_MERGE_RECOMMENDED = "DO_NOT_MERGE_RECOMMENDED"
    INCOMPLETE = "INCOMPLETE"
    READY_TO_MERGE = "READY_TO_MERGE"


class CouncilTriggerReason(StrEnum):
    """Classification explaining why multi-seat Council review activated."""

    PROTECTED_BRANCH = "protected_branch"
    PROMOTION = "promotion"
    PROTECTED_PROMOTION = "protected_promotion"


class PromotionMatchSource(StrEnum):
    """Provenance level for identifying a Pull Request as a Promotion PR."""

    TRUSTED_SPEC = "trusted_spec"
    METADATA = "metadata"
    EXPLICIT_CLI = "explicit_cli"


@dataclass(frozen=True)
class SeatCharter:
    """Orthogonal blind reviewer charter."""

    seat_id: str
    label: str
    focus: str


SEAT_CATALOG: tuple[SeatCharter, ...] = (
    SeatCharter(
        seat_id="correctness",
        label="Correctness & Concurrency",
        focus=(
            "Audit functional bugs, edge cases, state/locking races, silent failures, "
            "exception handling, resource cleanup, and contract mismatches."
        ),
    ),
    SeatCharter(
        seat_id="security_invariants",
        label="Security & AGENTS.md Invariants",
        focus=(
            "Audit the 6 AGENTS.md core invariants (`-c core.hooksPath=/dev/null` on all git "
            "subprocesses, symlink/path boundaries, sanitized subprocess env scrubbing, "
            "read-only FastAPI/SSE endpoints, epistemic reviewer isolation with zero lessons, "
            "and clean tool-repo hygiene) plus command/path/markdown injection and secret safety. "
            "Require a concrete reachable trigger and real consequence (wrong functional output, "
            "runtime crash, data corruption/loss, unauthorized disclosure, or approval/boundary "
            "bypass) for blocking severity. Treat local-host TOCTOU filesystem race conditions "
            "assuming concurrent local write access (a tracked escaping symlink needs no hostile "
            "local writer and remains blocking), speculative Markdown/prompt injection via "
            "malformed filenames without proven disclosure or execution consequence, and "
            "hypothetical forced history rollbacks (`git reset --hard`) of protected target "
            "branches without a concrete breach of an active contract as rebuttable non-blocking "
            "(`minor`) presumptions unless a concrete trigger and consequence are proven."
        ),
    ),
    SeatCharter(
        seat_id="tests_regression",
        label="Tests, Regression & Rollback",
        focus=(
            "Audit missing regression and failure-path tests, test flakiness or nondeterminism, "
            "hot-path performance budgets, and rollback safety. Require a concrete reachable "
            "trigger and real behavioral regression or contract breach (wrong functional output, "
            "runtime crash, data corruption/loss, unauthorized disclosure, or approval/boundary "
            "bypass) for blocking severity; treat recursive defensive layering, stylistic "
            "preferences, and pure 'add a test' suggestions without a concrete behavioral "
            "regression as rebuttable non-blocking (`minor`) presumptions while preserving "
            "explicit Spec requirements."
        ),
    ),
    SeatCharter(
        seat_id="api_compatibility",
        label="API, CLI & Schema Compatibility",
        focus=(
            "Audit CLI flags/exit codes, FastAPI routes, OpenAPI/TypeScript schema sync, "
            "SQLite WAL schema, `fc/state` handoff envelopes, and config schema compatibility."
        ),
    ),
    SeatCharter(
        seat_id="maintainability_scope",
        label="Maintainability & Scope Discipline",
        focus=(
            "Audit diff scope discipline against the PR goal, unintended side effects, "
            "dead or duplicated code, and clarity/maintainability."
        ),
    ),
)


@dataclass(frozen=True)
class ResolvedCouncilMember:
    """Resolved runner/model/effort tuple assigned to one or more Council seats."""

    runner_kind: str
    model: str | None = None
    effort: ReasoningEffort | None = None
    source: Literal["configured", "primary", "auto_peer", "cli"] = "primary"


@dataclass(frozen=True)
class BoundCouncilTarget:
    """Immutable binding of a Council member preset, runner instance, and executable."""

    source: Literal["configured", "primary", "auto_peer", "cli"]
    member_index: int | None
    member: ResolvedCouncilMember
    runner: Any
    executable: str | None = None


@dataclass(frozen=True)
class CouncilExecutionPlan:
    """Frozen per-run multi-seat Council execution plan and deterministic fingerprint."""

    trigger: CouncilTriggerReason | None
    effective_mode: Literal["blocking", "advisory", "off"]
    seats: int
    max_parallel_seats: int
    members: tuple[ResolvedCouncilMember, ...]
    unavailable_seat_policy: UnavailableSeatPolicy = "peer_runner"
    auto_detect_peer_runner: bool = True

    @property
    def is_active(self) -> bool:
        return (
            self.trigger is not None
            and self.effective_mode != "off"
            and self.seats >= MIN_COUNCIL_SEATS
            and bool(self.members)
        )

    @property
    def is_blocking(self) -> bool:
        return self.is_active and self.effective_mode == "blocking"

    def seat_assignments(self) -> tuple[tuple[SeatCharter, ResolvedCouncilMember], ...]:
        """Return ordered `(SeatCharter, ResolvedCouncilMember)` assignments."""
        if not self.is_active:
            return ()
        selected = SEAT_CATALOG[: self.seats]
        return tuple(
            (charter, self.members[idx % len(self.members)]) for idx, charter in enumerate(selected)
        )

    def plan_digest(self) -> str:
        """Return deterministic SHA-256 fingerprint over trigger, mode, seats, and assignments."""
        if not self.is_active:
            payload: dict[str, Any] = {"active": False}
        else:
            payload = {
                "active": True,
                "trigger": self.trigger.value if self.trigger is not None else None,
                "effective_mode": self.effective_mode,
                "seats": self.seats,
                "unavailable_seat_policy": self.unavailable_seat_policy,
                "assignments": [
                    {
                        "seat_index": idx + 1,
                        "seat_id": charter.seat_id,
                        "runner": member.runner_kind,
                        "model": member.model,
                        "effort": member.effort.value if member.effort is not None else None,
                    }
                    for idx, (charter, member) in enumerate(self.seat_assignments())
                ],
            }
            if self.is_blocking:
                payload["unified_council_loop"] = True
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True)
class CouncilSeatResult:
    """Outcome of a single blind Council reviewer seat."""

    seat_index: int
    charter: SeatCharter
    runner_name: str
    requested_model: str | None = None
    requested_effort: ReasoningEffort | None = None
    status: Literal["ok", "error"] = "ok"
    duration_ms: int = 0
    review_result: ReviewResult | None = None
    error: str | None = None
    executed_runner_name: str | None = None
    executed_model: str | None = None
    executed_effort: ReasoningEffort | None = None
    reassigned_from: str | None = None
    reassign_reason_code: str | None = None
    reassign_reason: str | None = None


def seat_effective_runner_name(seat: CouncilSeatResult) -> str | None:
    """Return executed runner name when invoked, or requested runner for legacy ok results."""
    if seat.executed_runner_name is not None:
        return seat.executed_runner_name
    if seat.status == "ok" and seat.review_result is not None:
        return seat.runner_name
    return None


def seat_effective_model_effort(
    seat: CouncilSeatResult,
) -> tuple[str | None, ReasoningEffort | None]:
    """Return `(model, effort)` for display without leaking failed preset onto `None` peer."""
    if seat.reassigned_from is not None or seat.executed_runner_name is not None:
        return seat.executed_model, seat.executed_effort
    return seat.requested_model, seat.requested_effort


def compute_council_provenance(
    plan: CouncilExecutionPlan,
    seat_results: Sequence[CouncilSeatResult],
) -> tuple[int, bool]:
    """Return `(reassigned_seats_count, degraded_homogeneity)` from plan & seat outcomes."""
    reassigned_count = sum(1 for seat in seat_results if seat.reassigned_from is not None)
    assigned_kinds = (
        {member.runner_kind for _charter, member in plan.seat_assignments()}
        if plan.is_active
        else {seat.runner_name for seat in seat_results}
    )
    succeeded_kinds = {
        eff_runner
        for seat in seat_results
        if seat.status == "ok"
        and seat.review_result is not None
        and (eff_runner := seat_effective_runner_name(seat)) is not None
    }
    degraded_homogeneity = len(assigned_kinds) > 1 and len(succeeded_kinds) < len(assigned_kinds)
    return reassigned_count, degraded_homogeneity


@dataclass(frozen=True)
class CouncilExecutionResult:
    """Aggregate result of executing all blind Council seats."""

    plan: CouncilExecutionPlan
    seat_results: tuple[CouncilSeatResult, ...]
    findings: list[ReviewFinding]
    merged_result: ReviewResult
    verdict: CouncilVerdict
    complete: bool
    duration_ms: int
    error_summary: str = ""
    contributing_seats: tuple[tuple[int, ...], ...] = ()

    @property
    def failed_seats(self) -> tuple[CouncilSeatResult, ...]:
        return tuple(
            seat for seat in self.seat_results if seat.status != "ok" or seat.review_result is None
        )

    @property
    def reassigned_seats(self) -> tuple[CouncilSeatResult, ...]:
        return tuple(seat for seat in self.seat_results if seat.reassigned_from is not None)

    @property
    def degraded_homogeneity(self) -> bool:
        _count, degraded = compute_council_provenance(self.plan, self.seat_results)
        return degraded

    @property
    def executed_reviewer_identities(self) -> tuple[tuple[str, str | None], ...]:
        return self._reviewer_identities()

    def _reviewer_identities(
        self, reporters: set[int] | None = None
    ) -> tuple[tuple[str, str | None], ...]:
        seen: list[tuple[str, str | None]] = []
        for seat in self.seat_results:
            if reporters is not None and seat.seat_index not in reporters:
                continue
            if (
                seat.status != "ok"
                or seat.review_result is None
                or seat.review_result.completion_status != ReviewCompletionStatus.COMPLETE
            ):
                continue
            eff_runner = seat_effective_runner_name(seat)
            if eff_runner is None:
                continue
            eff_model, _eff_effort = seat_effective_model_effort(seat)
            pair = (eff_runner, eff_model)
            if pair not in seen:
                seen.append(pair)
        return tuple(seen)

    def contributors_for_findings(
        self, findings: Sequence[ReviewFinding]
    ) -> tuple[tuple[str, str | None], ...]:
        """Return executed `(runner_kind, executed_model)` identities contributing to `findings`."""
        # Fuzzy matching is not transitive. Follow the actual merge even when a later
        # report replaced the winner. Grounding and stage ID assignment preserve these fields.
        if len(self.contributing_seats) != len(self.findings):
            return self.executed_reviewer_identities if findings else ()

        def key(item: ReviewFinding) -> tuple[str | None, int | None, str, str]:
            return item.file_path, item.line, item.category, item.title

        reporters: set[int] = set()
        for finding in findings:
            matches = [
                indices
                for merged, indices in zip(self.findings, self.contributing_seats, strict=True)
                if key(merged) == key(finding)
            ]
            if len(matches) != 1 or not matches[0]:
                return self.executed_reviewer_identities
            reporters.update(matches[0])

        return self._reviewer_identities(reporters)


class CouncilIncompleteError(RuntimeError):
    """Raised when Blocking Council fails to collect valid results from all expected seats."""

    def __init__(
        self,
        message: str,
        *,
        execution_result: CouncilExecutionResult | None = None,
    ) -> None:
        super().__init__(redact_text(message))
        self.execution_result = execution_result


@dataclass(frozen=True)
class PromotionMatchResult:
    """Result of evaluating whether a Pull Request is a Promotion PR with provenance."""

    is_promotion: bool
    source: PromotionMatchSource | None = None
    matched_spec_id: str | None = None
    conflict_error: str | None = None


@dataclass(frozen=True)
class PrCouncilTriggerResult:
    """Combined protected-branch and Promotion trigger resolution for a local PR review."""

    trigger: CouncilTriggerReason | None
    promotion: PromotionMatchResult
    is_protected_branch: bool
    error: str | None = None


def infer_runner_kind(runner: Any) -> str:
    """Return canonical runner identifier for a reviewer runner instance."""
    from forgecruise.ade.orca import OrcaAgentRunner

    if isinstance(runner, OrcaAgentRunner):
        raise ValueError("Orca cannot participate in Council review")
    if isinstance(runner, CodexRunner):
        return RunnerKind.CODEX.value
    if isinstance(runner, AntigravityRunner):
        return RunnerKind.ANTIGRAVITY.value
    if isinstance(runner, MockRunner):
        return RunnerKind.MOCK.value
    explicit = getattr(runner, "runner_kind", None)
    if isinstance(explicit, RunnerKind):
        if explicit == RunnerKind.ORCA:
            raise ValueError("Orca cannot participate in Council review")
        return explicit.value
    if isinstance(explicit, str) and explicit.strip():
        cleaned = explicit.strip().lower()
        if cleaned == RunnerKind.ORCA.value:
            raise ValueError("Orca cannot participate in Council review")
        return cleaned
    return type(runner).__name__.lower()


def validate_council_member_runners(
    *,
    config: ProjectConfig,
    council_member_runners: Sequence[AgentRunner] | None,
) -> tuple[AgentRunner, ...]:
    """Validate or construct independent per-member runners for Council seats."""
    from forgecruise.ade.orca import OrcaAgentRunner

    configured = config.review_policy.council.members
    if council_member_runners is None:
        if not configured:
            return ()
        from forgecruise.factory import build_council_member_runners

        built = build_council_member_runners(config)
        return tuple(built or ())

    runners = tuple(council_member_runners)
    for runner in runners:
        if isinstance(runner, OrcaAgentRunner):
            raise ValueError("Orca cannot participate in Council review")

    if configured:
        if len(runners) != len(configured):
            raise ValueError(
                f"Expected {len(configured)} council_member_runners matching "
                f"review_policy.council.members, got {len(runners)}"
            )
        for idx, (member_cfg, runner) in enumerate(zip(configured, runners, strict=True)):
            known_concrete = isinstance(runner, (CodexRunner, AntigravityRunner, MockRunner))
            has_explicit_kind = getattr(runner, "runner_kind", None) is not None
            if known_concrete or has_explicit_kind:
                actual_kind = infer_runner_kind(runner)
                if actual_kind != member_cfg.runner.value:
                    raise ValueError(
                        f"Council member {idx} is configured as {member_cfg.runner.value!r} "
                        f"but received runner of kind {actual_kind!r}"
                    )
            if member_cfg.runner not in (RunnerKind.ANTIGRAVITY, RunnerKind.CODEX):
                raise ValueError(
                    f"Council member {idx} has unsupported runner {member_cfg.runner.value!r}"
                )
    return runners


def inactive_council_plan(
    *,
    trigger: CouncilTriggerReason | None = None,
) -> CouncilExecutionPlan:
    """Return an explicit inactive `CouncilExecutionPlan`."""
    return CouncilExecutionPlan(
        trigger=trigger,
        effective_mode="off",
        seats=0,
        max_parallel_seats=1,
        members=(),
    )


def resolve_spec_council_trigger(
    config: ProjectConfig, spec: SpecContract
) -> CouncilTriggerReason | None:
    """Classify Council trigger against the original `SpecContract` and `ProjectConfig`."""
    council = config.review_policy.council
    is_prot = council.on_protected_branches and config.is_protected_branch(spec.target_branch)
    is_promo = council.on_promotion and spec.is_promotion
    if is_prot and is_promo:
        return CouncilTriggerReason.PROTECTED_PROMOTION
    if is_prot:
        return CouncilTriggerReason.PROTECTED_BRANCH
    if is_promo:
        return CouncilTriggerReason.PROMOTION
    return None


def _probe_peer_readonly_ready(
    peer_kind: str,
    *,
    which_fn: Callable[[str], str | None] | None = None,
    probe_fn: Callable[..., RunnerCapabilities] | None = None,
) -> tuple[bool, str | None]:
    """Check whether headless peer `peer_kind` is ready for read-only Council review."""
    if peer_kind == RunnerKind.CODEX.value:
        bin_name = "codex"
    elif peer_kind == RunnerKind.ANTIGRAVITY.value:
        bin_name = "agy"
    else:
        return False, None

    if which_fn is not None and probe_fn is None:
        found = which_fn(bin_name)
        return (found is not None, found)

    prober = probe_fn or probe_runner_capabilities
    caps = prober(peer_kind)
    if caps.supports_readonly_review and caps.review_flags:
        return True, caps.binary
    return False, caps.binary


def resolve_council_execution_plan(
    *,
    config: ProjectConfig,
    spec: SpecContract,
    stage: str,
    primary_runner: AgentRunner,
    primary_model: str | None = None,
    primary_effort: ReasoningEffort | None = None,
    skip_review: bool = False,
    which_fn: Callable[[str], str | None] | None = None,
    probe_fn: Callable[..., RunnerCapabilities] | None = None,
) -> CouncilExecutionPlan:
    """Resolve the frozen `CouncilExecutionPlan` for an engine execution stage."""
    from forgecruise.ade.orca import OrcaAgentRunner

    if isinstance(primary_runner, OrcaAgentRunner):
        raise ValueError("Orca cannot participate in Council review")

    if stage != "converge" or skip_review or (spec.is_promotion and not spec.integration_review):
        return inactive_council_plan(trigger=None)

    trigger = resolve_spec_council_trigger(config, spec)
    if trigger is None:
        return inactive_council_plan(trigger=None)

    policy = config.review_policy.council
    if policy.mode == "off":
        return inactive_council_plan(trigger=trigger)

    effective_mode: Literal["blocking", "advisory", "off"]
    if policy.mode == "blocking":
        effective_mode = "blocking"
    elif policy.mode == "advisory":
        effective_mode = "advisory"
    else:
        # `auto`: blocking on real headless runners or explicit members; off on MockRunner/doubles.
        if policy.members or isinstance(primary_runner, (CodexRunner, AntigravityRunner)):
            effective_mode = "blocking"
        else:
            return inactive_council_plan(trigger=trigger)

    resolved_members: list[ResolvedCouncilMember] = []
    if policy.members:
        for member in policy.members:
            resolved_members.append(
                ResolvedCouncilMember(
                    runner_kind=member.runner.value,
                    model=member.model,
                    effort=member.effort,
                    source="configured",
                )
            )
    else:
        primary_kind = infer_runner_kind(primary_runner)
        eff_primary_model = (
            primary_model if primary_model is not None else getattr(primary_runner, "model", None)
        )
        eff_primary_effort = (
            primary_effort
            if primary_effort is not None
            else getattr(primary_runner, "effort", None)
        )
        resolved_members.append(
            ResolvedCouncilMember(
                runner_kind=primary_kind,
                model=eff_primary_model,
                effort=eff_primary_effort,
                source="primary",
            )
        )
        if (
            policy.auto_detect_peer_runner
            and policy.seats >= 2
            and isinstance(primary_runner, (CodexRunner, AntigravityRunner))
        ):
            peer_kind = (
                RunnerKind.ANTIGRAVITY.value
                if isinstance(primary_runner, CodexRunner)
                else RunnerKind.CODEX.value
            )
            peer_ready, _peer_bin = _probe_peer_readonly_ready(
                peer_kind,
                which_fn=which_fn,
                probe_fn=probe_fn,
            )
            if peer_ready:
                resolved_members.append(
                    ResolvedCouncilMember(
                        runner_kind=peer_kind,
                        model=None,
                        effort=None,
                        source="auto_peer",
                    )
                )

    return CouncilExecutionPlan(
        trigger=trigger,
        effective_mode=effective_mode,
        seats=policy.seats,
        max_parallel_seats=policy.max_parallel_seats,
        members=tuple(resolved_members),
        unavailable_seat_policy=policy.unavailable_seat_policy,
        auto_detect_peer_runner=policy.auto_detect_peer_runner,
    )


def _extract_summary_eli5_lines(body: str) -> list[str]:
    """Return non-fenced, non-blockquote lines inside `## Summary (ELI5)` section(s)."""
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    captured: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    in_summary = False
    summary_level = 0

    for line in normalized.split("\n"):
        if fence_char is not None:
            close_re = re.compile(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$")
            if close_re.match(line):
                fence_char = None
                fence_len = 0
            continue

        fence_match = _FENCE_OPEN_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            info = fence_match.group(2)
            # Backtick info strings cannot contain backticks in CommonMark.
            if marker[0] == "`" and "`" in info:
                pass
            else:
                fence_char = marker[0]
                fence_len = len(marker)
                continue

        heading_match = _HEADING_RE.match(line)
        if heading_match:
            level = len(heading_match.group(1))
            heading_text = heading_match.group(2).strip().lower()
            if heading_text == "summary (eli5)":
                in_summary = True
                summary_level = level
                continue
            if in_summary and level <= summary_level:
                in_summary = False
                summary_level = 0
            continue

        if not in_summary:
            continue
        if _BLOCKQUOTE_RE.match(line):
            continue
        captured.append(line)

    return captured


def detect_promotion_pr(
    *,
    title: str,
    body: str,
    head_ref_name: str,
    base_ref_name: str,
    is_cross_repository: bool = False,
    spec_store: FilesystemSpecStore | None = None,
    explicit_promotion: bool = False,
) -> PromotionMatchResult:
    """Detect whether a PR is a Promotion PR with strict provenance separation."""
    title_match = _PROMOTE_TITLE_RE.match(title.strip())
    title_promote_id = title_match.group(1).upper() if title_match else None

    # Priority 1 — Trusted Control-Plane Store (`TRUSTED_SPEC`)
    if spec_store is not None and not is_cross_repository:
        try:
            all_specs = spec_store.list_specs(include_archived=True)
        except (OSError, SpecValidationError) as exc:
            return PromotionMatchResult(
                is_promotion=False,
                conflict_error=f"Failed to read trusted Spec store for Promotion matching: {exc}",
            )

        spec_by_id = {item.id.upper(): item for item in all_specs}
        active_matches = [
            item
            for item in all_specs
            if not item.archived
            and item.is_promotion
            and item.promote_from == head_ref_name
            and item.target_branch == base_ref_name
        ]
        archived_matches = [
            item
            for item in all_specs
            if item.archived
            and item.is_promotion
            and item.promote_from == head_ref_name
            and item.target_branch == base_ref_name
        ]

        if len(active_matches) > 1:
            ids = ", ".join(sorted(item.id for item in active_matches))
            return PromotionMatchResult(
                is_promotion=False,
                conflict_error=(
                    f"Ambiguous Promotion PR: multiple active Promotion Specs ({ids}) "
                    f"match `{head_ref_name}` -> `{base_ref_name}`."
                ),
            )

        if title_promote_id is not None:
            named = spec_by_id.get(title_promote_id)
            if named is not None:
                if (
                    not named.is_promotion
                    or named.promote_from != head_ref_name
                    or named.target_branch != base_ref_name
                ):
                    return PromotionMatchResult(
                        is_promotion=False,
                        conflict_error=(
                            f"Promotion PR title ID `{title_promote_id}` conflicts with trusted "
                            f"Spec store entry (`promote_from={named.promote_from!r}`, "
                            f"`target_branch={named.target_branch!r}` vs PR "
                            f"`{head_ref_name}` -> `{base_ref_name}`)."
                        ),
                    )
                if named.archived and active_matches:
                    active_ids = ", ".join(sorted(item.id for item in active_matches))
                    return PromotionMatchResult(
                        is_promotion=False,
                        conflict_error=(
                            f"Archived Promotion PR title ID `{title_promote_id}` conflicts with "
                            f"active Promotion Spec(s) ({active_ids}) for "
                            f"`{head_ref_name}` -> `{base_ref_name}`."
                        ),
                    )
                return PromotionMatchResult(
                    is_promotion=True,
                    source=PromotionMatchSource.TRUSTED_SPEC,
                    matched_spec_id=named.id,
                )

            if active_matches or archived_matches:
                existing_ids = ", ".join(
                    sorted(item.id for item in [*active_matches, *archived_matches])
                )
                return PromotionMatchResult(
                    is_promotion=False,
                    conflict_error=(
                        f"Promotion PR title ID `{title_promote_id}` does not exist in trusted "
                        f"Spec store, conflicting with store Promotion Spec(s) ({existing_ids}) "
                        f"for `{head_ref_name}` -> `{base_ref_name}`."
                    ),
                )
        else:
            if len(active_matches) == 1:
                return PromotionMatchResult(
                    is_promotion=True,
                    source=PromotionMatchSource.TRUSTED_SPEC,
                    matched_spec_id=active_matches[0].id,
                )
            if archived_matches and not explicit_promotion:
                archived_ids = ", ".join(sorted(item.id for item in archived_matches))
                return PromotionMatchResult(
                    is_promotion=False,
                    conflict_error=(
                        f"Refusing to blindly match historical archived Promotion Spec(s) "
                        f"({archived_ids}) for `{head_ref_name}` -> `{base_ref_name}` without "
                        "an explicit matching `PROMOTE-*` ID in the PR title."
                    ),
                )

    # Priority 2 — Self-Reported PR Metadata (`METADATA`, same-repo only, no trusted match/conflict)
    if not is_cross_repository and title_promote_id is not None:
        summary_lines = _extract_summary_eli5_lines(body)
        promo_markers: list[tuple[str, str]] = []
        spec_markers: list[str] = []
        for line in summary_lines:
            for src, dst in _SUMMARY_PROMOTION_RE.findall(line):
                promo_markers.append((src.strip(), dst.strip()))
            for raw_spec_id in _SUMMARY_SPEC_RE.findall(line):
                spec_markers.append(raw_spec_id.strip().upper())

        if len(promo_markers) == 1 and promo_markers[0] == (head_ref_name, base_ref_name):
            spec_id_consistent = not spec_markers or (
                len(spec_markers) == 1 and spec_markers[0] == title_promote_id
            )
            if spec_id_consistent:
                return PromotionMatchResult(
                    is_promotion=True,
                    source=PromotionMatchSource.METADATA,
                    matched_spec_id=title_promote_id,
                )

    # Priority 3 — Explicit CLI Flag (`EXPLICIT_CLI`)
    if explicit_promotion:
        return PromotionMatchResult(
            is_promotion=True,
            source=PromotionMatchSource.EXPLICIT_CLI,
            matched_spec_id=None,
        )

    return PromotionMatchResult(is_promotion=False)


def resolve_pr_council_trigger(
    config: ProjectConfig,
    *,
    title: str,
    body: str,
    head_ref_name: str,
    base_ref_name: str,
    is_cross_repository: bool = False,
    spec_store: FilesystemSpecStore | None = None,
    explicit_promotion: bool = False,
) -> PrCouncilTriggerResult:
    """Resolve local PR Council trigger across `protected_branches` and Promotion PR rules."""
    council = config.review_policy.council
    is_prot = council.on_protected_branches and config.is_protected_branch(base_ref_name)
    promo = detect_promotion_pr(
        title=title,
        body=body,
        head_ref_name=head_ref_name,
        base_ref_name=base_ref_name,
        is_cross_repository=is_cross_repository,
        spec_store=spec_store,
        explicit_promotion=explicit_promotion,
    )

    if promo.conflict_error is not None:
        if is_prot:
            return PrCouncilTriggerResult(
                trigger=CouncilTriggerReason.PROTECTED_BRANCH,
                promotion=PromotionMatchResult(
                    is_promotion=False,
                    source=None,
                    matched_spec_id=None,
                    conflict_error=promo.conflict_error,
                ),
                is_protected_branch=True,
                error=None,
            )
        return PrCouncilTriggerResult(
            trigger=None,
            promotion=promo,
            is_protected_branch=False,
            error=promo.conflict_error,
        )

    is_promo = promo.is_promotion and (council.on_promotion or explicit_promotion)
    if is_prot and is_promo:
        return PrCouncilTriggerResult(
            trigger=CouncilTriggerReason.PROTECTED_PROMOTION,
            promotion=promo,
            is_protected_branch=True,
        )
    if is_prot:
        return PrCouncilTriggerResult(
            trigger=CouncilTriggerReason.PROTECTED_BRANCH,
            promotion=PromotionMatchResult(is_promotion=False),
            is_protected_branch=True,
        )
    if is_promo:
        return PrCouncilTriggerResult(
            trigger=CouncilTriggerReason.PROMOTION,
            promotion=promo,
            is_protected_branch=False,
        )
    return PrCouncilTriggerResult(
        trigger=None,
        promotion=promo,
        is_protected_branch=False,
    )


def build_engine_seat_spec(
    eval_spec: SpecContract,
    charter: SeatCharter,
    *,
    trigger: CouncilTriggerReason,
    member_model: str | None,
    member_effort: ReasoningEffort | None,
) -> SpecContract:
    """Clone `eval_spec` for one blind Council seat with zero Lessons and zero model leakage."""
    charter_header = "\n".join(
        [
            f"## Council Seat Charter: `{charter.seat_id}` — {charter.label}",
            charter.focus,
            "",
            "## Review Constraints",
            f"- Council trigger: `{trigger.value}`.",
            "- Inspect the read-only worktree and unified diff strictly through this seat's "
            "charter lens.",
            "- Do NOT modify any file in the worktree.",
            "- Epistemic isolation: zero engineering Lessons are injected into independent review.",
            "- Anchor every `blocker` or `major` finding with concrete `file_path`, `line`, and "
            "`evidence_trace`.",
            "- Return `findings: []` if there are no genuine defects within this seat's charter.",
            "",
            "---",
            "",
        ]
    )
    existing_body = eval_spec.body_markdown.strip()
    body_markdown = f"{charter_header}{existing_body}\n" if existing_body else charter_header
    return eval_spec.model_copy(
        update={
            "review_model": member_model,
            "review_effort": member_effort,
            "body_markdown": body_markdown,
        }
    )


def build_pr_seat_spec(
    pr: Any,
    charter: SeatCharter,
    *,
    trigger: CouncilTriggerReason,
    matched_spec_id: str | None = None,
    promotion_source: PromotionMatchSource | None = None,
    member_model: str | None = None,
    member_effort: ReasoningEffort | None = None,
) -> SpecContract:
    """Build an in-memory `SpecContract` for one local PR blind Council seat (zero lessons)."""
    bounded_body = str(pr.body or "").strip()
    if len(bounded_body) > _MAX_PR_BODY_IN_PROMPT_CHARS:
        bounded_body = bounded_body[:_MAX_PR_BODY_IN_PROMPT_CHARS].rstrip() + "\n... [truncated]"

    pr_title = str(pr.title or "").strip() or f"Pull Request #{pr.number}"
    context_lines = [
        f"- PR: #{pr.number} — {pr_title}",
        f"- Trigger: `{trigger.value}`",
        f"- Base branch: `{pr.base_ref_name}` (`{pr.base_ref_oid or 'unknown'}`)",
        f"- Head branch: `{pr.head_ref_name}` (`{pr.head_ref_oid}`)",
    ]
    if promotion_source is not None:
        prov_label = promotion_source.value
        if matched_spec_id:
            context_lines.append(
                f"- Promotion provenance: `{prov_label}` (Spec `{matched_spec_id}`)"
            )
        else:
            context_lines.append(f"- Promotion provenance: `{prov_label}`")

    body_markdown = "\n".join(
        [
            f"## Council Seat Charter: `{charter.seat_id}` — {charter.label}",
            charter.focus,
            "",
            "## Review Constraints",
            "- Inspect the read-only worktree and unified diff strictly through this seat's "
            "charter lens.",
            "- Do NOT modify any file in the worktree.",
            "- Anchor every `blocker` or `major` finding with concrete `file_path`, `line`, and "
            "`evidence_trace`.",
            "- Return `findings: []` if there are no genuine defects within this seat's charter.",
            "",
            "## Target Pull Request Context",
            *context_lines,
            "",
            "### PR Description",
            bounded_body or "(empty)",
        ]
    )
    return SpecContract(
        id=f"PR-{pr.number:03d}",
        title=f"PR #{pr.number} [{charter.seat_id}]: {pr_title}",
        kind=SpecKind.FEAT,
        target_branch=pr.base_ref_name,
        review_model=member_model,
        review_effort=member_effort,
        body_markdown=body_markdown,
    )


def _extract_runner_executable(runner: Any) -> str | None:
    """Extract the configured CLI executable path from a runner instance when available."""
    if isinstance(runner, CodexRunner):
        return runner.codex_bin
    if isinstance(runner, AntigravityRunner):
        return runner.agy_bin
    for attr in ("codex_bin", "agy_bin", "binary"):
        val = getattr(runner, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _bind_runner_without_ctor_leakage(runner: Any, member: ResolvedCouncilMember) -> Any:
    """Return a runner bound to `member.(model, effort)` with zero constructor-default leakage."""
    if isinstance(runner, CodexRunner):
        model_leaks = member.model is None and runner.model is not None
        effort_leaks = member.effort is None and runner.effort is not None
        if model_leaks or effort_leaks:
            cloned = CodexRunner(
                codex_bin=runner.codex_bin,
                model=member.model,
                effort=member.effort,
                timeout_sec=runner.timeout_sec,
                coding_timeout_sec=runner.coding_timeout_sec,
                review_timeout_sec=runner.review_timeout_sec,
                runner_fn=runner._runner_fn,
                stop_event=runner._stop_event,
                supports_output_schema=runner._supports_output_schema_cached,
                allow_shell_inspection=runner.allow_shell_inspection,
                capabilities=runner._capabilities,
            )
            cloned.codex_bin = runner.codex_bin
            return cloned
    elif isinstance(runner, AntigravityRunner):
        model_leaks = member.model is None and runner.model is not None
        effort_leaks = member.effort is None and runner.effort is not None
        if model_leaks or effort_leaks:
            cloned_agy = AntigravityRunner(
                agy_bin=runner.agy_bin,
                model=member.model,
                effort=member.effort,
                timeout_sec=runner.timeout_sec,
                coding_timeout_sec=runner.coding_timeout_sec,
                review_timeout_sec=runner.review_timeout_sec,
                runner_fn=runner._runner_fn,
                stop_event=runner._stop_event,
                allow_shell_inspection=runner.allow_shell_inspection,
                capabilities=runner._capabilities,
            )
            cloned_agy.agy_bin = runner.agy_bin
            return cloned_agy
    return runner


def _normalize_bound_target(target: BoundCouncilTarget) -> BoundCouncilTarget:
    runner = (
        _bind_runner_without_ctor_leakage(target.runner, target.member)
        if target.runner is not None
        else None
    )
    executable = target.executable or (
        _extract_runner_executable(runner) if runner is not None else None
    )
    return BoundCouncilTarget(
        source=target.source,
        member_index=target.member_index,
        member=target.member,
        runner=runner,
        executable=executable,
    )


def _explicit_runner_kind_label(runner: Any) -> str | None:
    raw = getattr(runner, "runner_kind", None)
    if isinstance(raw, RunnerKind):
        return raw.value
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    return None


def _validate_bound_target(
    target: BoundCouncilTarget,
    *,
    for_failover: bool = False,
    allow_unlabeled_test_double: bool = False,
) -> None:
    """Validate a `BoundCouncilTarget` against Orca/Mock/unknown-runner and kind mismatches."""
    from forgecruise.ade.orca import OrcaAgentRunner

    runner = target.runner
    expected_kind = target.member.runner_kind.strip().lower()
    if expected_kind == RunnerKind.ORCA.value:
        raise ValueError("Orca cannot participate in Council review")
    if runner is None:
        return
    if isinstance(runner, OrcaAgentRunner):
        raise ValueError("Orca cannot participate in Council review")

    explicit_kind = _explicit_runner_kind_label(runner)
    if explicit_kind == RunnerKind.ORCA.value:
        raise ValueError("Orca cannot participate in Council review")

    if isinstance(runner, MockRunner):
        if for_failover:
            raise RunnerUnavailableError(
                "MockRunner cannot fill an unavailable Council seat",
                reason_code="runner_unavailable",
            )
        if expected_kind != RunnerKind.MOCK.value:
            raise ValueError(
                f"Council target expects runner kind {expected_kind!r} but received MockRunner"
            )
        return

    if isinstance(runner, CodexRunner):
        if expected_kind != RunnerKind.CODEX.value:
            raise ValueError(
                f"Council target expects runner kind {expected_kind!r} but received CodexRunner"
            )
        return

    if isinstance(runner, AntigravityRunner):
        if expected_kind != RunnerKind.ANTIGRAVITY.value:
            raise ValueError(
                f"Council target expects runner kind {expected_kind!r} "
                "but received AntigravityRunner"
            )
        return

    if explicit_kind is not None:
        if for_failover and explicit_kind not in HEADLESS_PEER_KINDS:
            raise RunnerUnavailableError(
                f"Runner kind {explicit_kind!r} is not an eligible headless Council peer",
                reason_code="runner_unavailable",
            )
        if explicit_kind != expected_kind:
            raise ValueError(
                f"Council target expects runner kind {expected_kind!r} "
                f"but received runner of kind {explicit_kind!r}"
            )
        return

    if for_failover:
        if expected_kind not in HEADLESS_PEER_KINDS:
            raise RunnerUnavailableError(
                f"Runner kind {expected_kind!r} is not an eligible headless Council peer",
                reason_code="runner_unavailable",
            )
        mod = getattr(type(runner), "__module__", "") or ""
        if mod.startswith("forgecruise."):
            raise RunnerUnavailableError(
                f"Unsupported production runner {type(runner).__name__!r} for Council failover",
                reason_code="runner_unavailable",
            )
        raw_name = getattr(runner, "runner_name", None)
        if isinstance(raw_name, str) and raw_name.strip():
            norm_name = raw_name.strip().lower()
            if norm_name not in HEADLESS_PEER_KINDS or norm_name != expected_kind:
                raise ValueError(
                    f"Council failover target expects {expected_kind!r} "
                    f"but received runner_name={norm_name!r}"
                )
            return
        if not allow_unlabeled_test_double:
            raise RunnerUnavailableError(
                f"Unidentified runner {type(runner).__name__!r} cannot fill an unavailable seat",
                reason_code="runner_unavailable",
            )


def _check_real_runner_binary(
    runner: Any,
    *,
    which_fn: Callable[[str], str | None] | None = None,
) -> None:
    """Verify binary availability for real CLI runners without `_runner_fn`."""
    if isinstance(runner, CodexRunner) and runner._runner_fn is None:
        binary = runner.codex_bin
        if which_fn is not None:
            missing = not Path(binary).is_file() and which_fn(binary) is None
        else:
            missing = is_executable_missing_or_unexecutable(binary)
        if missing:
            raise RunnerUnavailableError(
                f"Configured Council runner binary {binary!r} not found",
                reason_code="binary_missing",
            )
    elif isinstance(runner, AntigravityRunner) and runner._runner_fn is None:
        binary = runner.agy_bin
        if which_fn is not None:
            missing = not Path(binary).is_file() and which_fn(binary) is None
        else:
            missing = is_executable_missing_or_unexecutable(binary)
        if missing:
            raise RunnerUnavailableError(
                f"Configured Council runner binary {binary!r} not found",
                reason_code="binary_missing",
            )


def _preflight_peer_target_ready(
    target: BoundCouncilTarget,
    *,
    which_fn: Callable[[str], str | None] | None = None,
    probe_fn: Callable[..., RunnerCapabilities] | None = None,
) -> tuple[bool, str, str]:
    """Check whether a candidate peer target is preflight-ready before binding it."""
    if target.runner is None:
        return (
            False,
            "binary_missing",
            f"Council peer runner binary for {target.member.runner_kind!r} not found",
        )
    try:
        _check_real_runner_binary(target.runner, which_fn=which_fn)
    except RunnerUnavailableError as exc:
        return False, exc.reason_code, redact_text(str(exc))

    runner = target.runner
    if (
        isinstance(runner, (CodexRunner, AntigravityRunner))
        and runner._runner_fn is None
        and (which_fn is None or probe_fn is not None)
    ):
        caps = (
            probe_fn(target.member.runner_kind, binary=target.executable)
            if probe_fn is not None
            else runner.probe_capabilities()
        )
        if not caps.supports_readonly_review or not caps.review_flags:
            reason_code = "binary_missing" if caps.binary is None else "runner_unavailable"
            detail = caps.error or f"{target.member.runner_kind} read-only review unavailable"
            return False, reason_code, redact_text(detail)
    return True, "", ""


@dataclass(frozen=True)
class _UnavailableEntry:
    reason_code: str
    detail: str


class _RoundUnavailabilityRegistry:
    """Thread-safe per-round unavailability registry with scoped key granularity.

    Never held during I/O, semaphore acquisition, or backoff delays.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str, str], _UnavailableEntry] = {}

    @staticmethod
    def _normalized_model(model: str | None) -> str:
        return (model or "").strip().lower()

    @staticmethod
    def _exec_key(target: BoundCouncilTarget) -> str:
        return (target.executable or target.member.runner_kind).strip()

    @staticmethod
    def _account_scope(target: BoundCouncilTarget) -> str:
        return target.member.runner_kind.strip().lower()

    def _keys_for_lookup(self, target: BoundCouncilTarget) -> tuple[tuple[str, str, str], ...]:
        kind = target.member.runner_kind.strip().lower()
        norm_model = self._normalized_model(target.member.model)
        exec_key = self._exec_key(target)
        scope = self._account_scope(target)
        return (
            ("binary", kind, exec_key),
            ("account", kind, scope),
            ("model", kind, norm_model),
            ("transient", kind, norm_model),
        )

    def _key_for_publish(
        self, target: BoundCouncilTarget, *, reason_code: str
    ) -> tuple[str, str, str]:
        kind = target.member.runner_kind.strip().lower()
        if reason_code in {"binary_missing", "runner_unavailable"}:
            return ("binary", kind, self._exec_key(target))
        if reason_code in {"auth_failed", "quota_exceeded"}:
            return ("account", kind, self._account_scope(target))
        if reason_code == "transient_exhausted":
            return ("transient", kind, self._normalized_model(target.member.model))
        return ("model", kind, self._normalized_model(target.member.model))

    def lookup(self, target: BoundCouncilTarget) -> _UnavailableEntry | None:
        keys = self._keys_for_lookup(target)
        with self._lock:
            for key in keys:
                entry = self._entries.get(key)
                if entry is not None:
                    return entry
        return None

    def publish(self, target: BoundCouncilTarget, *, reason_code: str, detail: str) -> None:
        key = self._key_for_publish(target, reason_code=reason_code)
        entry = _UnavailableEntry(reason_code=reason_code, detail=redact_text(detail))
        with self._lock:
            self._entries.setdefault(key, entry)


def _acquire_council_semaphore(
    semaphore: threading.Semaphore,
    stop_event: threading.Event,
    *,
    poll_interval: float = _SEMAPHORE_POLL_SEC,
) -> None:
    """Acquire `semaphore` with bounded polling so stop/abort events cancel cleanly."""
    while True:
        if stop_event.is_set():
            raise RuntimeError("Council review cancelled")
        if semaphore.acquire(timeout=poll_interval):
            if stop_event.is_set():
                semaphore.release()
                raise RuntimeError("Council review cancelled")
            return


def _default_invoke_review(
    runner: Any,
    request: ReviewRequest,
    *,
    stop_event: threading.Event | None = None,
) -> ReviewResult:
    sub_stop = resolve_subprocess_stop_event(stop_event)
    if sub_stop is not None and sub_stop.is_set():
        raise RuntimeError("Council review cancelled")
    accepts_stop = False
    if sub_stop is not None:
        try:
            sig = inspect.signature(runner.run_review)
            accepts_stop = "stop_event" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_stop = False
    if accepts_stop and sub_stop is not None:
        return cast(ReviewResult, runner.run_review(request, stop_event=sub_stop))
    return cast(ReviewResult, runner.run_review(request))


@dataclass(frozen=True)
class _TargetAttemptOutcome:
    ok: bool
    invoked: bool
    review_result: ReviewResult | None = None
    failover_eligible: bool = False
    reason_code: str | None = None
    error_detail: str = ""
    reported_duration_ms: int = 0


def compute_engine_council_verdict(
    *,
    complete: bool,
    findings: Sequence[ReviewFinding],
) -> CouncilVerdict:
    """Compute engine Council verdict from completeness and post-processed findings."""
    if not complete:
        return CouncilVerdict.INCOMPLETE
    has_blocking = any(
        item.disposition == FindingDisposition.ACTIVE and item.severity.blocks_merge
        for item in findings
    )
    if has_blocking:
        return CouncilVerdict.DO_NOT_MERGE_RECOMMENDED
    return CouncilVerdict.READY_TO_MERGE


def _peer_kind_for(runner_kind: str) -> str | None:
    cleaned = runner_kind.strip().lower()
    if cleaned == RunnerKind.CODEX.value:
        return RunnerKind.ANTIGRAVITY.value
    if cleaned == RunnerKind.ANTIGRAVITY.value:
        return RunnerKind.CODEX.value
    return None


def execute_council_seats(
    *,
    plan: CouncilExecutionPlan,
    run_id: str,
    round_num: int,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    diff_text: str,
    changed_files: Sequence[str],
    timeout_sec: int | None,
    build_seat_spec_fn: Callable[[SeatCharter, ResolvedCouncilMember], SpecContract],
    runner_for_member_fn: Callable[[int, ResolvedCouncilMember], Any] | None = None,
    member_targets: Sequence[BoundCouncilTarget] | None = None,
    primary_target: BoundCouncilTarget | None = None,
    auto_peer_factory: Callable[[str], BoundCouncilTarget | None] | None = None,
    seat_target_factory: Callable[[int, BoundCouncilTarget], BoundCouncilTarget] | None = None,
    invoke_fn: Callable[..., ReviewResult] | None = None,
    stop_event: threading.Event | None = None,
    seat_run_id_fn: Callable[[int, SeatCharter], str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    probe_fn: Callable[..., RunnerCapabilities] | None = None,
    agent_call_semaphore: threading.Semaphore | None = None,
    worktree_integrity_check: Callable[[], str | None] | None = None,
    model_retry_delays: Sequence[float] | None = None,
    transient_retry_delays: Sequence[float] | None = None,
    allow_unlabeled_test_double_peer: bool = False,
    diff_manifest: Sequence[DiffManifestEntry] = (),
    target_branch: str | None = None,
    include_working_tree: bool = False,
    untracked_files: Sequence[str] = (),
) -> CouncilExecutionResult:
    """Execute blind Council seats with single-owner retry, peer failover & integrity guard."""
    from forgecruise.review import ReadOnlyReviewViolationError, merge_and_dedupe_shard_findings

    immediate_stop = resolve_subprocess_stop_event(stop_event)
    if immediate_stop is not None and immediate_stop.is_set():
        raise RuntimeError("Council review cancelled")

    assignments = plan.seat_assignments()
    if not assignments:
        raise CouncilIncompleteError("Council execution plan has no active seat assignments")

    bound_members: list[BoundCouncilTarget] = []
    if member_targets is not None:
        if len(member_targets) != len(plan.members):
            raise ValueError(
                f"Expected {len(plan.members)} member_targets matching plan.members, "
                f"got {len(member_targets)}"
            )
        for target in member_targets:
            normalized = _normalize_bound_target(target)
            _validate_bound_target(normalized, for_failover=False)
            bound_members.append(normalized)
    else:
        if runner_for_member_fn is None:
            raise ValueError("Either member_targets or runner_for_member_fn must be provided")
        for member_idx, member in enumerate(plan.members):
            runner = runner_for_member_fn(member_idx, member)
            normalized = _normalize_bound_target(
                BoundCouncilTarget(
                    source=member.source,
                    member_index=member_idx,
                    member=member,
                    runner=runner,
                    executable=_extract_runner_executable(runner),
                )
            )
            _validate_bound_target(normalized, for_failover=False)
            bound_members.append(normalized)

    normalized_primary_target: BoundCouncilTarget | None = None
    if primary_target is not None:
        normalized_primary_target = _normalize_bound_target(primary_target)
        _validate_bound_target(normalized_primary_target, for_failover=False)

    invoker = invoke_fn or _default_invoke_review
    eff_model_delays = tuple(
        DEFAULT_MODEL_RETRY_DELAYS if model_retry_delays is None else model_retry_delays
    )
    eff_transient_delays = tuple(
        DEFAULT_TRANSIENT_RETRY_DELAYS if transient_retry_delays is None else transient_retry_delays
    )
    max_workers = max(1, min(len(assignments), plan.max_parallel_seats))

    registry = _RoundUnavailabilityRegistry()
    abort_event = threading.Event()
    combined = combine_stop_events(immediate_stop, abort_event)
    effective_stop: threading.Event = combined if combined is not None else abort_event

    violation_lock = threading.Lock()
    first_violation: list[ReadOnlyReviewViolationError] = []

    auto_peer_lock = threading.Lock()
    auto_peer_cache: dict[str, BoundCouncilTarget | None] = {}

    def _record_violation(err: ReadOnlyReviewViolationError) -> None:
        with violation_lock:
            if not first_violation:
                first_violation.append(err)
        abort_event.set()

    def _get_violation() -> ReadOnlyReviewViolationError | None:
        with violation_lock:
            return first_violation[0] if first_violation else None

    def _check_integrity_or_raise() -> None:
        existing = _get_violation()
        if existing is not None:
            raise existing
        if worktree_integrity_check is None:
            return
        try:
            detail = worktree_integrity_check()
        except ReadOnlyReviewViolationError as exc:
            _record_violation(exc)
            raise
        if detail:
            err = ReadOnlyReviewViolationError(detail)
            _record_violation(err)
            raise err

    def _raise_if_aborted_or_cancelled() -> None:
        existing = _get_violation()
        if existing is not None:
            raise existing
        if abort_event.is_set():
            raise RuntimeError("Council review aborted")
        if immediate_stop is not None and immediate_stop.is_set():
            raise RuntimeError("Council review cancelled")

    def _build_default_auto_peer(peer_kind: str) -> BoundCouncilTarget | None:
        ready, peer_bin = _probe_peer_readonly_ready(
            peer_kind,
            which_fn=which_fn,
            probe_fn=probe_fn,
        )
        if not ready:
            return None
        if peer_kind == RunnerKind.CODEX.value:
            peer_runner: Any = CodexRunner(
                codex_bin=peer_bin or "codex",
                model=None,
                effort=None,
                review_timeout_sec=timeout_sec,
            )
            if peer_bin:
                peer_runner.codex_bin = peer_bin
        elif peer_kind == RunnerKind.ANTIGRAVITY.value:
            peer_runner = AntigravityRunner(
                agy_bin=peer_bin or "agy",
                model=None,
                effort=None,
                review_timeout_sec=timeout_sec,
            )
            if peer_bin:
                peer_runner.agy_bin = peer_bin
        else:
            return None
        return _normalize_bound_target(
            BoundCouncilTarget(
                source="auto_peer",
                member_index=None,
                member=ResolvedCouncilMember(
                    runner_kind=peer_kind,
                    model=None,
                    effort=None,
                    source="auto_peer",
                ),
                runner=peer_runner,
                executable=peer_bin or _extract_runner_executable(peer_runner),
            )
        )

    def _select_single_peer_target(failed_kind: str) -> BoundCouncilTarget | None:
        """Select at most one eligible peer target of distinct headless kind B != A."""
        peer_kind = _peer_kind_for(failed_kind)
        if peer_kind is None:
            return None

        def _is_candidate_eligible(cand: BoundCouncilTarget) -> bool:
            try:
                _validate_bound_target(
                    cand,
                    for_failover=True,
                    allow_unlabeled_test_double=allow_unlabeled_test_double_peer,
                )
            except (RunnerUnavailableError, ValueError):
                return False
            if registry.lookup(cand) is not None:
                return False
            ready, reason_code, detail = _preflight_peer_target_ready(
                cand,
                which_fn=which_fn,
                probe_fn=probe_fn,
            )
            if not ready:
                registry.publish(cand, reason_code=reason_code, detail=detail)
                return False
            return True

        # Tier 1: Configured/CLI members in plan.members (declaration order).
        # If ANY configured/CLI entry exists for kind B, NEVER fall through to primary or auto B.
        configured_b = [
            target
            for target in bound_members
            if target.source in {"configured", "cli"}
            and target.member.runner_kind.strip().lower() == peer_kind
        ]
        if configured_b:
            for cand in configured_b:
                if _is_candidate_eligible(cand):
                    return cand
            return None

        # Tier 2: Effective stage primary review runner (in-plan or out-of-plan) if kind B.
        primary_candidates = [
            target
            for target in bound_members
            if target.source == "primary" and target.member.runner_kind.strip().lower() == peer_kind
        ]
        if (
            not primary_candidates
            and normalized_primary_target is not None
            and normalized_primary_target.member.runner_kind.strip().lower() == peer_kind
        ):
            primary_candidates = [normalized_primary_target]

        if primary_candidates:
            for cand in primary_candidates:
                if _is_candidate_eligible(cand):
                    return cand
            return None

        # Existing in-plan auto_peer entry for kind B (when already discovered during planning).
        in_plan_auto_b = [
            target
            for target in bound_members
            if target.source == "auto_peer"
            and target.member.runner_kind.strip().lower() == peer_kind
        ]
        if in_plan_auto_b:
            for cand in in_plan_auto_b:
                if _is_candidate_eligible(cand):
                    return cand
            return None

        # Tier 3: Implicit discovery ONLY when kind B is unconfigured AND auto_detect_peer_runner.
        if not plan.auto_detect_peer_runner:
            return None

        with auto_peer_lock:
            cached_hit = peer_kind in auto_peer_cache
            cached_peer = auto_peer_cache.get(peer_kind)
        if not cached_hit:
            built_peer = (
                auto_peer_factory(peer_kind)
                if auto_peer_factory is not None
                else _build_default_auto_peer(peer_kind)
            )
            normalized_peer = (
                _normalize_bound_target(built_peer) if built_peer is not None else None
            )
            with auto_peer_lock:
                auto_peer_cache.setdefault(peer_kind, normalized_peer)
                cached_peer = auto_peer_cache[peer_kind]

        if cached_peer is not None and _is_candidate_eligible(cached_peer):
            return cached_peer
        return None

    def _execute_bound_target(
        target: BoundCouncilTarget,
        *,
        seat_index: int,
        charter: SeatCharter,
        is_peer: bool,
    ) -> _TargetAttemptOutcome:
        _raise_if_aborted_or_cancelled()
        _validate_bound_target(
            target,
            for_failover=is_peer,
            allow_unlabeled_test_double=allow_unlabeled_test_double_peer,
        )

        if target.runner is None:
            detail = f"Configured Council runner binary for {target.member.runner_kind!r} not found"
            registry.publish(target, reason_code="binary_missing", detail=detail)
            return _TargetAttemptOutcome(
                ok=False,
                invoked=False,
                failover_eligible=True,
                reason_code="binary_missing",
                error_detail=redact_text(detail),
            )

        total_attempts = 0
        model_retries_used = 0
        transient_retries_used = 0
        any_invoked = False
        reported_duration_ms = 0

        seat_run_id = (
            seat_run_id_fn(seat_index, charter)
            if seat_run_id_fn is not None
            else f"{run_id}-seat-{seat_index}-{charter.seat_id}"
        )

        while True:
            _raise_if_aborted_or_cancelled()
            cached_pre = registry.lookup(target)
            if cached_pre is not None:
                return _TargetAttemptOutcome(
                    ok=False,
                    invoked=any_invoked,
                    failover_eligible=True,
                    reason_code=cached_pre.reason_code,
                    error_detail=cached_pre.detail,
                    reported_duration_ms=reported_duration_ms,
                )

            if agent_call_semaphore is not None:
                _acquire_council_semaphore(agent_call_semaphore, effective_stop)

            retry_delay: float | None = None
            try:
                _raise_if_aborted_or_cancelled()
                # Permit-ordered sharing: ALWAYS recheck unavailability AFTER semaphore admission.
                cached_post = registry.lookup(target)
                if cached_post is not None:
                    return _TargetAttemptOutcome(
                        ok=False,
                        invoked=any_invoked,
                        failover_eligible=True,
                        reason_code=cached_post.reason_code,
                        error_detail=cached_post.detail,
                        reported_duration_ms=reported_duration_ms,
                    )

                try:
                    _check_real_runner_binary(target.runner, which_fn=which_fn)
                except RunnerUnavailableError as exc:
                    safe_detail = redact_text(str(exc)) or type(exc).__name__
                    registry.publish(target, reason_code=exc.reason_code, detail=safe_detail)
                    return _TargetAttemptOutcome(
                        ok=False,
                        invoked=any_invoked,
                        failover_eligible=True,
                        reason_code=exc.reason_code,
                        error_detail=safe_detail,
                        reported_duration_ms=reported_duration_ms,
                    )

                seat_spec = build_seat_spec_fn(charter, target.member)
                request = ReviewRequest(
                    run_id=seat_run_id,
                    spec=seat_spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    round_num=round_num,
                    diff_text=diff_text,
                    changed_files=list(changed_files),
                    diff_manifest=list(diff_manifest),
                    target_branch=target_branch or seat_spec.target_branch,
                    include_working_tree=include_working_tree,
                    untracked_files=list(untracked_files),
                    review_mode=ReviewMode.FULL,
                    timeout_sec=timeout_sec,
                    model=target.member.model,
                    effort=target.member.effort,
                )

                total_attempts += 1
                any_invoked = True
                try:
                    result = invoker(target.runner, request, stop_event=effective_stop)
                except ReadOnlyReviewViolationError as exc:
                    _record_violation(exc)
                    raise
                except Exception as exc:
                    # Per-attempt integrity check BEFORE retry, failover, or cancellation.
                    _check_integrity_or_raise()
                    _raise_if_aborted_or_cancelled()

                    safe_detail = redact_text(str(exc)) or type(exc).__name__
                    if isinstance(exc, RunnerTimeoutError):
                        return _TargetAttemptOutcome(
                            ok=False,
                            invoked=True,
                            failover_eligible=False,
                            error_detail=safe_detail,
                            reported_duration_ms=reported_duration_ms,
                        )
                    if isinstance(exc, RunnerUnavailableError):
                        registry.publish(target, reason_code=exc.reason_code, detail=safe_detail)
                        return _TargetAttemptOutcome(
                            ok=False,
                            invoked=True,
                            failover_eligible=True,
                            reason_code=exc.reason_code,
                            error_detail=safe_detail,
                            reported_duration_ms=reported_duration_ms,
                        )
                    if isinstance(exc, ModelUnavailableError):
                        if (
                            model_retries_used < len(eff_model_delays)
                            and total_attempts < MAX_ATTEMPTS_PER_BOUND_TARGET
                        ):
                            retry_delay = eff_model_delays[model_retries_used]
                            model_retries_used += 1
                        else:
                            registry.publish(
                                target, reason_code=exc.reason_code, detail=safe_detail
                            )
                            return _TargetAttemptOutcome(
                                ok=False,
                                invoked=True,
                                failover_eligible=True,
                                reason_code=exc.reason_code,
                                error_detail=safe_detail,
                                reported_duration_ms=reported_duration_ms,
                            )
                    elif isinstance(exc, TransientRunnerError):
                        if (
                            transient_retries_used < len(eff_transient_delays)
                            and total_attempts < MAX_ATTEMPTS_PER_BOUND_TARGET
                        ):
                            retry_delay = eff_transient_delays[transient_retries_used]
                            transient_retries_used += 1
                        else:
                            registry.publish(
                                target,
                                reason_code="transient_exhausted",
                                detail=safe_detail,
                            )
                            return _TargetAttemptOutcome(
                                ok=False,
                                invoked=True,
                                failover_eligible=True,
                                reason_code="transient_exhausted",
                                error_detail=safe_detail,
                                reported_duration_ms=reported_duration_ms,
                            )
                    else:
                        return _TargetAttemptOutcome(
                            ok=False,
                            invoked=True,
                            failover_eligible=False,
                            error_detail=safe_detail,
                            reported_duration_ms=reported_duration_ms,
                        )
                else:
                    if result is None:
                        _check_integrity_or_raise()
                        return _TargetAttemptOutcome(
                            ok=False,
                            invoked=True,
                            failover_eligible=False,
                            error_detail="Reviewer returned None ReviewResult",
                            reported_duration_ms=reported_duration_ms,
                        )
                    reported_duration_ms += max(0, int(result.duration_ms or 0))
                    if result.completion_status != ReviewCompletionStatus.COMPLETE:
                        _check_integrity_or_raise()
                        reason = (
                            (result.incomplete_reason or "").strip()
                            or result.summary.strip()
                            or (
                                "Reviewer returned non-complete status "
                                f"({result.completion_status.value})"
                            )
                        )
                        return _TargetAttemptOutcome(
                            ok=False,
                            invoked=True,
                            failover_eligible=False,
                            error_detail=redact_text(reason),
                            reported_duration_ms=reported_duration_ms,
                        )
                    return _TargetAttemptOutcome(
                        ok=True,
                        invoked=True,
                        review_result=result,
                        reported_duration_ms=reported_duration_ms,
                    )
            finally:
                if agent_call_semaphore is not None:
                    agent_call_semaphore.release()

            # Backoff strictly outside semaphore and registry lock.
            if retry_delay is not None:
                _raise_if_aborted_or_cancelled()
                if retry_delay > 0 and effective_stop.wait(retry_delay):
                    _raise_if_aborted_or_cancelled()
                _raise_if_aborted_or_cancelled()

    def _run_one(
        idx: int, charter: SeatCharter, member: ResolvedCouncilMember
    ) -> CouncilSeatResult:
        seat_index = idx + 1
        _raise_if_aborted_or_cancelled()
        seat_start = time.monotonic()
        base_seat_target = bound_members[idx % len(bound_members)]
        primary_seat_target = (
            _normalize_bound_target(seat_target_factory(idx, base_seat_target))
            if seat_target_factory is not None
            else base_seat_target
        )
        primary_outcome = _execute_bound_target(
            primary_seat_target,
            seat_index=seat_index,
            charter=charter,
            is_peer=False,
        )
        if primary_outcome.ok and primary_outcome.review_result is not None:
            wall_ms = int((time.monotonic() - seat_start) * 1000)
            elapsed_ms = max(wall_ms, primary_outcome.reported_duration_ms)
            return CouncilSeatResult(
                seat_index=seat_index,
                charter=charter,
                runner_name=member.runner_kind,
                requested_model=member.model,
                requested_effort=member.effort,
                status="ok",
                duration_ms=elapsed_ms,
                review_result=primary_outcome.review_result,
                executed_runner_name=member.runner_kind,
                executed_model=member.model,
                executed_effort=member.effort,
            )

        # Single-hop peer failover when policy == "peer_runner" and failure is eligible.
        if (
            plan.unavailable_seat_policy == "peer_runner"
            and primary_outcome.failover_eligible
            and primary_outcome.reason_code is not None
        ):
            _check_integrity_or_raise()
            _raise_if_aborted_or_cancelled()
            peer_target = _select_single_peer_target(member.runner_kind)
            if peer_target is not None:
                peer_outcome = _execute_bound_target(
                    peer_target,
                    seat_index=seat_index,
                    charter=charter,
                    is_peer=True,
                )
                wall_ms = int((time.monotonic() - seat_start) * 1000)
                total_reported = (
                    primary_outcome.reported_duration_ms + peer_outcome.reported_duration_ms
                )
                elapsed_ms = max(wall_ms, total_reported)
                if peer_outcome.ok and peer_outcome.review_result is not None:
                    return CouncilSeatResult(
                        seat_index=seat_index,
                        charter=charter,
                        runner_name=member.runner_kind,
                        requested_model=member.model,
                        requested_effort=member.effort,
                        status="ok",
                        duration_ms=elapsed_ms,
                        review_result=peer_outcome.review_result,
                        executed_runner_name=peer_target.member.runner_kind,
                        executed_model=peer_target.member.model,
                        executed_effort=peer_target.member.effort,
                        reassigned_from=member.runner_kind,
                        reassign_reason_code=primary_outcome.reason_code,
                        reassign_reason=redact_text(primary_outcome.error_detail),
                    )
                combined_err = redact_text(
                    f"{member.runner_kind} unavailable ({primary_outcome.reason_code}): "
                    f"{primary_outcome.error_detail}; "
                    f"peer {peer_target.member.runner_kind} failed: {peer_outcome.error_detail}"
                )
                return CouncilSeatResult(
                    seat_index=seat_index,
                    charter=charter,
                    runner_name=member.runner_kind,
                    requested_model=member.model,
                    requested_effort=member.effort,
                    status="error",
                    duration_ms=elapsed_ms,
                    review_result=None,
                    error=combined_err,
                    executed_runner_name=(
                        peer_target.member.runner_kind if peer_outcome.invoked else None
                    ),
                    executed_model=peer_target.member.model if peer_outcome.invoked else None,
                    executed_effort=peer_target.member.effort if peer_outcome.invoked else None,
                    reassigned_from=member.runner_kind,
                    reassign_reason_code=primary_outcome.reason_code,
                    reassign_reason=redact_text(primary_outcome.error_detail),
                )

        wall_ms = int((time.monotonic() - seat_start) * 1000)
        elapsed_ms = max(wall_ms, primary_outcome.reported_duration_ms)
        return CouncilSeatResult(
            seat_index=seat_index,
            charter=charter,
            runner_name=member.runner_kind,
            requested_model=member.model,
            requested_effort=member.effort,
            status="error",
            duration_ms=elapsed_ms,
            review_result=None,
            error=redact_text(primary_outcome.error_detail),
            executed_runner_name=member.runner_kind if primary_outcome.invoked else None,
            executed_model=member.model if primary_outcome.invoked else None,
            executed_effort=member.effort if primary_outcome.invoked else None,
        )

    seat_results: list[CouncilSeatResult] = []
    cancelled = False
    fatal_exc: Exception | None = None
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures: list[Future[CouncilSeatResult]] = [
            pool.submit(_run_one, idx, charter, member)
            for idx, (charter, member) in enumerate(assignments)
        ]
        pending: set[Future[CouncilSeatResult]] = set(futures)
        while pending:
            if abort_event.is_set() or (immediate_stop is not None and immediate_stop.is_set()):
                if immediate_stop is not None and immediate_stop.is_set():
                    cancelled = True
                for fut in pending:
                    fut.cancel()
                break
            done, pending = wait(pending, timeout=0.05)
            for fut in done:
                try:
                    seat_results.append(fut.result())
                except ReadOnlyReviewViolationError as exc:
                    _record_violation(exc)
                    for rem in pending:
                        rem.cancel()
                    break
                except Exception as exc:
                    if _get_violation() is not None or abort_event.is_set():
                        continue
                    if immediate_stop is not None and immediate_stop.is_set():
                        cancelled = True
                        break
                    if fatal_exc is None:
                        fatal_exc = exc
            if abort_event.is_set() or cancelled:
                for rem in pending:
                    rem.cancel()
                break

    # Outer baseline integrity recheck after all workers have joined (takes strict precedence).
    _check_integrity_or_raise()

    if cancelled or (immediate_stop is not None and immediate_stop.is_set()):
        raise RuntimeError("Council review cancelled")
    if fatal_exc is not None:
        raise fatal_exc

    seat_results.sort(key=lambda item: item.seat_index)
    expected_indices = list(range(1, plan.seats + 1))
    actual_indices = [item.seat_index for item in seat_results]
    valid_seats = [
        item
        for item in seat_results
        if item.status == "ok"
        and item.review_result is not None
        and item.review_result.completion_status == ReviewCompletionStatus.COMPLETE
    ]
    complete = (
        len(seat_results) == plan.seats
        and actual_indices == expected_indices
        and len(valid_seats) == plan.seats
    )

    succeeded_results = [item.review_result for item in valid_seats if item.review_result]
    source_shards: list[tuple[int, ...]] = []
    merged = merge_and_dedupe_shard_findings(
        succeeded_results,
        source_shards=source_shards,
        run_id=run_id,
        round_num=round_num,
    )
    total_duration_ms = sum(item.duration_ms for item in seat_results)
    reassigned_count, degraded_homogeneity = compute_council_provenance(plan, seat_results)
    reassigned_suffix = ""
    if reassigned_count > 0:
        reassigned_suffix = f", {reassigned_count} reassigned"
        if degraded_homogeneity:
            reassigned_suffix += ", degraded homogeneity"

    if complete:
        trigger_tag = plan.trigger.value if plan.trigger else "unknown"
        blocking_n = sum(
            1
            for f in merged.findings
            if f.disposition == FindingDisposition.ACTIVE and f.severity.blocks_merge
        )
        if blocking_n > 0:
            council_summary = (
                f"Council review ({plan.seats} seat(s), {trigger_tag}{reassigned_suffix}) "
                f"reported {blocking_n} blocking finding(s) ({len(merged.findings)} total)."
            )
        elif merged.findings:
            council_summary = (
                f"Council review ({plan.seats} seat(s), {trigger_tag}{reassigned_suffix}) "
                f"passed ({len(merged.findings)} non-blocking note(s))."
            )
        else:
            council_summary = (
                f"Council review ({plan.seats} seat(s), {trigger_tag}{reassigned_suffix}) "
                "passed with 0 findings."
            )
        merged = merged.model_copy(
            update={"summary": council_summary, "duration_ms": total_duration_ms}
        )
        error_summary = ""
    else:
        failed_parts = [
            f"seat {s.seat_index} ({s.charter.seat_id}/{s.runner_name}): "
            f"{redact_text(s.error or 'missing result')}"
            for s in seat_results
            if s.status != "ok"
            or s.review_result is None
            or s.review_result.completion_status != ReviewCompletionStatus.COMPLETE
        ]
        if len(seat_results) != plan.seats or actual_indices != expected_indices:
            failed_parts.append(f"expected seats {expected_indices}, received {actual_indices}")
        error_summary = redact_text(
            f"Council review incomplete ({len(valid_seats)}/{plan.seats} seat(s) succeeded): "
            + "; ".join(failed_parts)
        )
        merged = merged.model_copy(
            update={
                "summary": error_summary,
                "duration_ms": total_duration_ms,
                "completion_status": ReviewCompletionStatus.INCOMPLETE,
                "incomplete_reason": error_summary,
            }
        )

    verdict = compute_engine_council_verdict(complete=complete, findings=merged.findings)
    return CouncilExecutionResult(
        plan=plan,
        seat_results=tuple(seat_results),
        contributing_seats=tuple(
            tuple(valid_seats[i].seat_index for i in sources) for sources in source_shards
        ),
        findings=list(merged.findings),
        merged_result=merged,
        verdict=verdict,
        complete=complete,
        duration_ms=total_duration_ms,
        error_summary=error_summary,
    )


def _escape_md_cell(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\n", " ").replace("|", "\\|").strip()


def format_member_model_effort(model: str | None, effort: ReasoningEffort | None) -> str:
    """Format requested `(model, effort)` without fabricating backend model versions."""
    model_str = model if model else "default"
    effort_str = effort.value if effort is not None else "default"
    if model is None and effort is None:
        return "default"
    return f"{model_str} / {effort_str}"


def format_seat_runner_cell(seat: CouncilSeatResult) -> str:
    """Format seat runner Markdown cell distinguishing peer fill, peer failure, and uninvoked."""
    if seat.reassigned_from is not None:
        exec_name = seat.executed_runner_name or seat.runner_name
        if seat.status == "ok":
            return (
                f"`{_escape_md_cell(exec_name)}` "
                f"(filled from `{_escape_md_cell(seat.reassigned_from)}`)"
            )
        return (
            f"`{_escape_md_cell(exec_name)}` "
            f"(peer attempt from `{_escape_md_cell(seat.reassigned_from)}`)"
        )
    if seat.executed_runner_name is None and seat.status != "ok":
        return f"`{_escape_md_cell(seat.runner_name)}` (uninvoked)"
    eff_name = seat.executed_runner_name or seat.runner_name
    return f"`{_escape_md_cell(eff_name)}`"


def format_seat_note_cell(seat: CouncilSeatResult) -> str:
    """Format redacted, single-line seat notes including safe reassignment provenance."""
    if seat.status != "ok":
        raw = seat.error or ""
    elif seat.reassigned_from is not None:
        code_tag = f"[{seat.reassign_reason_code}] " if seat.reassign_reason_code else ""
        reason_part = f"{code_tag}{seat.reassign_reason or ''}".strip()
        summary_part = seat.review_result.summary.strip() if seat.review_result is not None else ""
        raw = (
            f"{reason_part} — {summary_part}"
            if (reason_part and summary_part)
            else (reason_part or summary_part)
        )
    else:
        raw = seat.review_result.summary if seat.review_result is not None else ""
    return _escape_md_cell(redact_text(raw))


def format_judge_summary_markdown(
    skeptic_summary: SkepticExecutionSummary | None,
) -> list[str]:
    """Render concise, redacted Markdown lines for Council Judge / Skeptic adjudication."""
    if skeptic_summary is None:
        return []
    if not skeptic_summary.invoked and skeptic_summary.unadjudicated_count <= 0:
        if skeptic_summary.candidate_count <= 0 or skeptic_summary.skip_reason is None:
            return []
        return [
            "",
            "### Council Judge",
            (
                f"- **Status:** skipped (`{_escape_md_cell(skeptic_summary.skip_reason)}`), "
                f"{skeptic_summary.candidate_count} candidate(s) preserved unadjudicated."
            ),
        ]

    lines = ["", "### Council Judge"]
    if skeptic_summary.invoked:
        lines.append(
            "- **Adjudication:** "
            f"{skeptic_summary.unchanged_confirmed_count} unchanged confirmed, "
            f"{skeptic_summary.severity_reduced_count} severity reduced, "
            f"{skeptic_summary.refuted_count} refuted, "
            f"{skeptic_summary.unadjudicated_count} unadjudicated "
            f"(candidates={skeptic_summary.candidate_count}, "
            f"completed={skeptic_summary.completed})."
        )
    else:
        reason = skeptic_summary.skip_reason or "no_independent_judge"
        lines.append(
            f"- **Adjudication:** skipped (`{_escape_md_cell(reason)}`), "
            f"{skeptic_summary.unadjudicated_count} unadjudicated "
            f"(candidates={skeptic_summary.candidate_count})."
        )

    if skeptic_summary.batches:
        for idx, batch in enumerate(skeptic_summary.batches, start=1):
            ver_model = batch.verifier_identity.requested_model or "default"
            ver_kind = _escape_md_cell(batch.verifier_identity.runner_kind)
            ver_label = f"`{ver_kind}/{_escape_md_cell(ver_model)}`"
            status_label = "ok" if batch.completed else "failed"
            err_note = f" — {_escape_md_cell(redact_text(batch.error))}" if batch.error else ""
            lines.append(
                f"- **Batch {idx} ({ver_label}, `{status_label}`):** "
                f"{len(batch.submitted_finding_ids)} submitted "
                f"({batch.unchanged_confirmed_count} unchanged confirmed, "
                f"{batch.severity_reduced_count} severity reduced, "
                f"{batch.refuted_count} refuted, "
                f"{batch.unadjudicated_count} unadjudicated){err_note}"
            )
    elif skeptic_summary.verifier_identity is not None and skeptic_summary.invoked:
        ver_model = skeptic_summary.verifier_identity.requested_model or "default"
        lines.append(
            f"- **Judge:** `{_escape_md_cell(skeptic_summary.verifier_identity.runner_kind)}/"
            f"{_escape_md_cell(ver_model)}`"
        )

    if skeptic_summary.verdict_rationales:
        for fid, rationale in list(skeptic_summary.verdict_rationales.items())[:10]:
            cleaned = _escape_md_cell(redact_text(rationale))
            if cleaned:
                lines.append(f"- `{_escape_md_cell(fid)}`: {cleaned}")

    return lines


def format_engine_council_comment(
    result: CouncilExecutionResult,
    *,
    head_sha: str,
    round_num: int | None = None,
    findings: Sequence[ReviewFinding] | None = None,
    verdict: CouncilVerdict | None = None,
    base_sha: str | None = None,
    skeptic_summary: SkepticExecutionSummary | None = None,
) -> str:
    """Render a concise, redacted Markdown PR comment for engine Council review."""
    eff_findings = list(findings) if findings is not None else list(result.findings)
    eff_verdict = (
        verdict
        if verdict is not None
        else compute_engine_council_verdict(complete=result.complete, findings=eff_findings)
    )
    eff_skeptic = (
        skeptic_summary if skeptic_summary is not None else result.merged_result.skeptic_summary
    )
    trigger_label = result.plan.trigger.value if result.plan.trigger is not None else "unknown"
    mode_label = result.plan.effective_mode
    succeeded_n = sum(
        1 for seat in result.seat_results if seat.status == "ok" and seat.review_result is not None
    )
    reassigned_n, degraded_homogeneity = compute_council_provenance(
        result.plan, result.seat_results
    )
    active_blocking = [
        item
        for item in eff_findings
        if item.disposition == FindingDisposition.ACTIVE and item.severity.blocks_merge
    ]
    non_blocking = [
        item
        for item in eff_findings
        if item.disposition == FindingDisposition.ACTIVE and not item.severity.blocks_merge
    ]
    refuted_n = sum(
        1 for item in eff_findings if item.disposition == FindingDisposition.REFUTED_BY_VERIFIER
    )

    heading = (
        f"## ForgeCruise Council Review ({mode_label.capitalize()}"
        + (f", Round {round_num}" if round_num is not None else "")
        + ")"
    )
    lines: list[str] = [
        heading,
        "",
        f"- **Trigger:** `{trigger_label}`",
        f"- **Mode:** `{mode_label}`",
        "- **Review Mode:** `full_council`",
        f"- **Verdict:** `{eff_verdict.value}`",
        f"- **Reviewed Commit:** `{head_sha}`",
    ]
    if base_sha:
        lines.append(f"- **Refs:** `{base_sha[:12]}..{head_sha[:12]}`")
    lines.append(f"- **Seats:** {succeeded_n}/{result.plan.seats} succeeded")
    if reassigned_n > 0:
        homogeneity_note = (
            " (degraded homogeneity)" if degraded_homogeneity else " (homogeneity unchanged)"
        )
        lines.append(f"- **Peer Reassignments:** {reassigned_n} seat(s){homogeneity_note}")
    lines.extend(
        [
            (
                f"- **Findings:** {len(active_blocking)} active blocking, "
                f"{len(non_blocking)} non-blocking"
                + (f", {refuted_n} refuted" if refuted_n else "")
            ),
            "",
            "| Seat | Charter | Runner | Model / Effort | Status | Findings | Duration | Notes |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )

    for seat in result.seat_results:
        findings_n = len(seat.review_result.findings) if seat.review_result is not None else 0
        duration_str = f"{seat.duration_ms / 1000:.1f}s"
        eff_model, eff_effort = seat_effective_model_effort(seat)
        model_effort = format_member_model_effort(eff_model, eff_effort)
        runner_cell = format_seat_runner_cell(seat)
        note_cell = format_seat_note_cell(seat)
        lines.append(
            f"| {seat.seat_index} | `{seat.charter.seat_id}` | {runner_cell} | "
            f"`{_escape_md_cell(model_effort)}` | `{seat.status}` | {findings_n} | "
            f"{duration_str} | {note_cell} |"
        )

    if active_blocking:
        lines.extend(["", "### Active Blocking Findings"])
        for item in active_blocking[:10]:
            loc = (
                f"`{item.file_path}:{item.line}`"
                if item.file_path and item.line is not None
                else (f"`{item.file_path}`" if item.file_path else "(general)")
            )
            lines.append(
                f"- **[{item.severity.value.upper()}]** `{item.category}` {loc} — **{item.title}**"
            )

    lines.extend(format_judge_summary_markdown(eff_skeptic))

    if not result.complete and result.error_summary:
        lines.extend(["", f"> **Incomplete:** {redact_text(result.error_summary)}"])

    lines.append("")
    return redact_text("\n".join(lines))
