"""Shared control-plane multi-seat blind Council review core for engine and local CLI."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import shutil
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, cast

from forgecruise.config import ProjectConfig, RunnerKind
from forgecruise.models import (
    FindingDisposition,
    ReasoningEffort,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    SpecContract,
    SpecKind,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import redact_text
from forgecruise.runners._protocol import RunnerExecutionError
from forgecruise.runners.antigravity import AntigravityRunner
from forgecruise.runners.codex import CodexRunner
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore, SpecValidationError
from forgecruise.workspace import resolve_subprocess_stop_event

MIN_COUNCIL_SEATS = 1
MAX_COUNCIL_SEATS = 5
DEFAULT_COUNCIL_SEATS = 3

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
            "and clean tool-repo hygiene) plus command/path/markdown injection and secret safety."
        ),
    ),
    SeatCharter(
        seat_id="tests_regression",
        label="Tests, Regression & Rollback",
        focus=(
            "Audit missing regression and failure-path tests, test flakiness or nondeterminism, "
            "hot-path performance budgets, and rollback safety."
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
class CouncilExecutionPlan:
    """Frozen per-run multi-seat Council execution plan and deterministic fingerprint."""

    trigger: CouncilTriggerReason | None
    effective_mode: Literal["blocking", "advisory", "off"]
    seats: int
    max_parallel_seats: int
    members: tuple[ResolvedCouncilMember, ...]

    @property
    def is_active(self) -> bool:
        return (
            self.trigger is not None
            and self.effective_mode != "off"
            and self.seats >= MIN_COUNCIL_SEATS
            and bool(self.members)
        )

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

    @property
    def failed_seats(self) -> tuple[CouncilSeatResult, ...]:
        return tuple(
            seat for seat in self.seat_results if seat.status != "ok" or seat.review_result is None
        )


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
            lookup = which_fn or shutil.which
            if isinstance(primary_runner, CodexRunner) and lookup("agy"):
                resolved_members.append(
                    ResolvedCouncilMember(
                        runner_kind=RunnerKind.ANTIGRAVITY.value,
                        model=None,
                        effort=None,
                        source="auto_peer",
                    )
                )
            elif isinstance(primary_runner, AntigravityRunner) and lookup("codex"):
                resolved_members.append(
                    ResolvedCouncilMember(
                        runner_kind=RunnerKind.CODEX.value,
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


def _check_real_runner_binary(
    runner: Any,
    *,
    which_fn: Callable[[str], str | None] | None = None,
) -> None:
    """Verify binary availability for real CLI runners without `_runner_fn`."""
    lookup = which_fn or shutil.which
    if isinstance(runner, CodexRunner) and runner._runner_fn is None:
        binary = runner.codex_bin
        if not Path(binary).is_file() and lookup(binary) is None:
            raise RunnerExecutionError(f"Configured Council runner binary {binary!r} not found")
    elif isinstance(runner, AntigravityRunner) and runner._runner_fn is None:
        binary = runner.agy_bin
        if not Path(binary).is_file() and lookup(binary) is None:
            raise RunnerExecutionError(f"Configured Council runner binary {binary!r} not found")


def _default_invoke_review(
    runner: Any,
    request: ReviewRequest,
    *,
    stop_event: threading.Event | None = None,
) -> ReviewResult:
    sub_stop = resolve_subprocess_stop_event(stop_event)
    if sub_stop is not None and sub_stop.is_set():
        raise RuntimeError("Council review cancelled")
    if sub_stop is not None:
        try:
            sig = inspect.signature(runner.run_review)
            if "stop_event" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return cast(ReviewResult, runner.run_review(request, stop_event=sub_stop))
        except (TypeError, ValueError):
            pass
    return cast(ReviewResult, runner.run_review(request))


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
    runner_for_member_fn: Callable[[int, ResolvedCouncilMember], Any],
    invoke_fn: Callable[..., ReviewResult] | None = None,
    stop_event: threading.Event | None = None,
    seat_run_id_fn: Callable[[int, SeatCharter], str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> CouncilExecutionResult:
    """Execute blind Council seats concurrently, strictly validating completeness."""
    from forgecruise.ade.orca import OrcaAgentRunner
    from forgecruise.review import merge_and_dedupe_shard_findings

    immediate_stop = resolve_subprocess_stop_event(stop_event)
    if immediate_stop is not None and immediate_stop.is_set():
        raise RuntimeError("Council review cancelled")

    assignments = plan.seat_assignments()
    if not assignments:
        raise CouncilIncompleteError("Council execution plan has no active seat assignments")

    invoker = invoke_fn or _default_invoke_review
    max_workers = max(1, min(len(assignments), plan.max_parallel_seats))

    def _run_one(
        idx: int, charter: SeatCharter, member: ResolvedCouncilMember
    ) -> CouncilSeatResult:
        seat_index = idx + 1
        if immediate_stop is not None and immediate_stop.is_set():
            raise RuntimeError("Council review cancelled")
        start = time.monotonic()
        try:
            runner = runner_for_member_fn(idx, member)
            if isinstance(runner, OrcaAgentRunner):
                raise ValueError("Orca cannot participate in Council review")
            if member.source == "configured":
                _check_real_runner_binary(runner, which_fn=which_fn)
            seat_spec = build_seat_spec_fn(charter, member)
            seat_run_id = (
                seat_run_id_fn(seat_index, charter)
                if seat_run_id_fn is not None
                else f"{run_id}-seat-{seat_index}-{charter.seat_id}"
            )
            request = ReviewRequest(
                run_id=seat_run_id,
                spec=seat_spec,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=round_num,
                diff_text=diff_text,
                changed_files=list(changed_files),
                review_mode=ReviewMode.FULL,
                timeout_sec=timeout_sec,
                model=member.model,
                effort=member.effort,
            )
            result = invoker(runner, request, stop_event=stop_event)
            elapsed_ms = (
                result.duration_ms
                if result is not None and result.duration_ms
                else int((time.monotonic() - start) * 1000)
            )
            if result is None:
                return CouncilSeatResult(
                    seat_index=seat_index,
                    charter=charter,
                    runner_name=member.runner_kind,
                    requested_model=member.model,
                    requested_effort=member.effort,
                    status="error",
                    duration_ms=elapsed_ms,
                    review_result=None,
                    error="Reviewer returned None ReviewResult",
                )
            if result.completion_status != ReviewCompletionStatus.COMPLETE:
                reason = (
                    (result.incomplete_reason or "").strip()
                    or result.summary.strip()
                    or f"Reviewer returned non-complete status ({result.completion_status.value})"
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
                    error=redact_text(reason),
                )
            return CouncilSeatResult(
                seat_index=seat_index,
                charter=charter,
                runner_name=member.runner_kind,
                requested_model=member.model,
                requested_effort=member.effort,
                status="ok",
                duration_ms=elapsed_ms,
                review_result=result,
            )
        except Exception as exc:
            if immediate_stop is not None and immediate_stop.is_set():
                raise
            elapsed_ms = int((time.monotonic() - start) * 1000)
            return CouncilSeatResult(
                seat_index=seat_index,
                charter=charter,
                runner_name=member.runner_kind,
                requested_model=member.model,
                requested_effort=member.effort,
                status="error",
                duration_ms=elapsed_ms,
                review_result=None,
                error=redact_text(str(exc)) or type(exc).__name__,
            )

    seat_results: list[CouncilSeatResult] = []
    cancelled = False
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures: list[Future[CouncilSeatResult]] = [
            pool.submit(_run_one, idx, charter, member)
            for idx, (charter, member) in enumerate(assignments)
        ]
        if immediate_stop is None:
            for fut in futures:
                seat_results.append(fut.result())
        else:
            pending: set[Future[CouncilSeatResult]] = set(futures)
            while pending:
                if immediate_stop.is_set():
                    cancelled = True
                    for fut in pending:
                        fut.cancel()
                    break
                done, pending = wait(pending, timeout=0.05)
                for fut in done:
                    if immediate_stop.is_set():
                        cancelled = True
                        break
                    try:
                        seat_results.append(fut.result())
                    except Exception:
                        if immediate_stop.is_set():
                            cancelled = True
                            break
                        raise
                if cancelled:
                    for fut in pending:
                        fut.cancel()
                    break

    if cancelled or (immediate_stop is not None and immediate_stop.is_set()):
        raise RuntimeError("Council review cancelled")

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
    merged = merge_and_dedupe_shard_findings(
        succeeded_results,
        run_id=run_id,
        round_num=round_num,
    )
    total_duration_ms = sum(item.duration_ms for item in seat_results)
    if complete:
        trigger_tag = plan.trigger.value if plan.trigger else "unknown"
        blocking_n = sum(
            1
            for f in merged.findings
            if f.disposition == FindingDisposition.ACTIVE and f.severity.blocks_merge
        )
        if blocking_n > 0:
            council_summary = (
                f"Council review ({plan.seats} seat(s), {trigger_tag}) "
                f"reported {blocking_n} blocking finding(s) ({len(merged.findings)} total)."
            )
        elif merged.findings:
            council_summary = (
                f"Council review ({plan.seats} seat(s), {trigger_tag}) "
                f"passed ({len(merged.findings)} non-blocking note(s))."
            )
        else:
            council_summary = (
                f"Council review ({plan.seats} seat(s), {trigger_tag}) passed with 0 findings."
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


def format_engine_council_comment(
    result: CouncilExecutionResult,
    *,
    head_sha: str,
    round_num: int | None = None,
    findings: Sequence[ReviewFinding] | None = None,
    verdict: CouncilVerdict | None = None,
) -> str:
    """Render a concise, redacted Markdown PR comment for engine Council review."""
    eff_findings = list(findings) if findings is not None else list(result.findings)
    eff_verdict = (
        verdict
        if verdict is not None
        else compute_engine_council_verdict(complete=result.complete, findings=eff_findings)
    )
    trigger_label = result.plan.trigger.value if result.plan.trigger is not None else "unknown"
    mode_label = result.plan.effective_mode
    succeeded_n = sum(
        1 for seat in result.seat_results if seat.status == "ok" and seat.review_result is not None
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
        f"- **Verdict:** `{eff_verdict.value}`",
        f"- **Reviewed Commit:** `{head_sha}`",
        f"- **Seats:** {succeeded_n}/{result.plan.seats} succeeded",
        (
            f"- **Findings:** {len(active_blocking)} active blocking, "
            f"{len(non_blocking)} non-blocking" + (f", {refuted_n} refuted" if refuted_n else "")
        ),
        "",
        "| Seat | Charter | Runner | Model / Effort | Status | Findings | Duration | Notes |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    for seat in result.seat_results:
        findings_n = len(seat.review_result.findings) if seat.review_result is not None else 0
        duration_str = f"{seat.duration_ms / 1000:.1f}s"
        model_effort = format_member_model_effort(seat.requested_model, seat.requested_effort)
        note = seat.error or (seat.review_result.summary if seat.review_result is not None else "")
        lines.append(
            f"| {seat.seat_index} | `{seat.charter.seat_id}` | `{seat.runner_name}` | "
            f"`{_escape_md_cell(model_effort)}` | `{seat.status}` | {findings_n} | "
            f"{duration_str} | {_escape_md_cell(note)} |"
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

    if not result.complete and result.error_summary:
        lines.extend(["", f"> **Incomplete:** {result.error_summary}"])

    lines.append("")
    return redact_text("\n".join(lines))
