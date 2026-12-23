"""Deterministic zero-token `MockRunner` for offline workflows, demos, and integration tests."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path

from forgecruise.models import (
    CodingRequest,
    CodingResult,
    FindingSeverity,
    FindingVerificationVerdict,
    Lesson,
    PocProposal,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    SpecContract,
)
from forgecruise.runners.codex import DEFAULT_CODING_TIMEOUT_SEC, RunnerTimeoutError


def _norm_rel_path(path: str | None) -> str | None:
    if path is None:
        return None
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned or None


@dataclass(frozen=True)
class MockFindingSpec:
    """Declarative review finding template for a `MockScenario` round."""

    severity: FindingSeverity
    title: str
    detail: str = ""
    category: str = "correctness"
    file_path: str | None = None
    line: int | None = 1
    evidence_trace: str = ""
    spec_clause: str | None = None
    origin_finding_id: str | None = None


@dataclass
class MockScenario:
    """Scripted coding, autofix, and review behavior for a specific Spec ID."""

    initial_files: dict[str, str] = field(default_factory=dict)
    autofix_files_by_round: dict[int, dict[str, str]] = field(default_factory=dict)
    findings_by_round: dict[int, list[MockFindingSpec]] = field(default_factory=dict)
    verifier_verdicts_by_round: dict[int, list[FindingVerificationVerdict]] = field(
        default_factory=dict
    )
    poc_proposals_by_round: dict[int, list[PocProposal]] = field(default_factory=dict)
    coding_duration_ms: int = 45
    review_duration_ms: int = 30
    coding_timeouts_before_success: int = 0
    coding_timeout_writes_progress: bool = True
    coding_timeout_violates_boundary_path: str | None = None
    autofix_timeouts_by_round: dict[int, int] = field(default_factory=dict)


def _default_target_file(spec: SpecContract) -> str:
    safe_tag = spec.id.lower().replace("-", "_")
    if spec.allowed_paths:
        first = spec.allowed_paths[0].rstrip("/")
        if first.endswith(".py") or "." in Path(first).name:
            return first
        return f"{first}/fc_{safe_tag}.py"
    return f"app/fc_{safe_tag}.py"


class MockRunner:
    """Zero-token deterministic runner recording all coding (with lessons) and review calls."""

    def __init__(self, scenarios: dict[str, MockScenario] | None = None) -> None:
        self.scenarios: dict[str, MockScenario] = dict(scenarios or {})
        self.coding_calls: list[tuple[CodingRequest, list[Lesson]]] = []
        self.review_calls: list[ReviewRequest] = []
        self._lock = threading.Lock()

    def register_scenario(self, spec_id: str, scenario: MockScenario) -> None:
        """Register or replace a deterministic `MockScenario` for `spec_id`."""
        self.scenarios[spec_id.strip().upper()] = scenario

    def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
        """Write deterministic file edits into `request.worktree_path`."""
        with self._lock:
            self.coding_calls.append((request, list(lessons)))
        scenario = self.scenarios.get(request.spec.id)

        if scenario is not None:
            required_timeouts = (
                scenario.autofix_timeouts_by_round.get(request.round_num, 0)
                if request.is_autofix
                else scenario.coding_timeouts_before_success
            )
            if request.continuation_attempt < required_timeouts:
                if scenario.coding_timeout_violates_boundary_path:
                    violating = (
                        request.worktree_path / scenario.coding_timeout_violates_boundary_path
                    )
                    violating.parent.mkdir(parents=True, exist_ok=True)
                    violating.write_text(
                        (
                            "# unauthorized edit during timeout attempt "
                            f"{request.continuation_attempt}\n"
                        ),
                        encoding="utf-8",
                    )
                elif scenario.coding_timeout_writes_progress:
                    candidate_files = (
                        scenario.autofix_files_by_round.get(request.round_num, {})
                        if request.is_autofix
                        else scenario.initial_files
                    )
                    target_rel = (
                        next(iter(sorted(candidate_files)))
                        if candidate_files
                        else _default_target_file(request.spec)
                    )
                    dest = request.worktree_path / target_rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(
                        (
                            f'"""Partial progress for {request.spec.id} '
                            f"(round {request.round_num}, "
                            f'attempt {request.continuation_attempt})."""\n'
                            f"ROUND = {request.round_num}\n"
                            f"PARTIAL_ATTEMPT = {request.continuation_attempt}\n"
                        ),
                        encoding="utf-8",
                    )
                effective_timeout = request.timeout_sec or DEFAULT_CODING_TIMEOUT_SEC
                stage = f"autofix round {request.round_num}" if request.is_autofix else "coding"
                raise RunnerTimeoutError(
                    f"MockRunner {stage} timed out after {effective_timeout}s "
                    f"(attempt {request.continuation_attempt})",
                    timeout_sec=effective_timeout,
                    elapsed_ms=scenario.coding_duration_ms,
                    partial_output=(
                        f"MockRunner partial output during {stage} "
                        f"attempt {request.continuation_attempt} for {request.spec.id}"
                    ),
                )

        files_to_write: dict[str, str]
        if scenario is not None:
            if request.is_autofix:
                files_to_write = dict(scenario.autofix_files_by_round.get(request.round_num, {}))
                if not files_to_write:
                    rel = _default_target_file(request.spec)
                    files_to_write = {
                        rel: (
                            f'"""Auto-fix round {request.round_num} for {request.spec.id}."""\n\n'
                            f"ROUND = {request.round_num}\n"
                        )
                    }
            else:
                files_to_write = dict(scenario.initial_files)
                if not files_to_write:
                    rel = _default_target_file(request.spec)
                    files_to_write = {
                        rel: f'"""Generated implementation for {request.spec.id}."""\n'
                    }
            duration_ms = scenario.coding_duration_ms
        else:
            rel = _default_target_file(request.spec)
            files_to_write = {
                rel: (
                    f'"""Autonomous code for {request.spec.id}: {request.spec.title}."""\n'
                    f"ROUND = {request.round_num}\n"
                )
            }
            duration_ms = 40

        for rel_path, content in files_to_write.items():
            dest = request.worktree_path / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        mode = f"autofix round {request.round_num}" if request.is_autofix else "initial coding"
        lesson_ids = ", ".join(item.id for item in lessons) if lessons else "none"
        return CodingResult(
            summary=f"Completed {mode} ({len(files_to_write)} file(s) updated)",
            output_log=(
                f"MockRunner {mode} for {request.spec.id}; "
                f"injected lessons: {lesson_ids}; files: {sorted(files_to_write)}"
            ),
            duration_ms=duration_ms,
        )

    def run_review(self, request: ReviewRequest) -> ReviewResult:
        """Produce deterministic review findings or skeptic verdicts with zero lesson inputs."""
        with self._lock:
            self.review_calls.append(request)
        scenario = self.scenarios.get(request.spec.id)

        if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
            if scenario is not None and request.round_num in scenario.verifier_verdicts_by_round:
                verdicts = list(scenario.verifier_verdicts_by_round[request.round_num])
                duration_ms = scenario.review_duration_ms
            else:
                verdicts = [
                    FindingVerificationVerdict(
                        finding_id=item.id,
                        confirmed=True,
                        rationale="Confirmed by MockRunner skeptic verifier.",
                    )
                    for item in request.prior_findings
                ]
                duration_ms = scenario.review_duration_ms if scenario is not None else 15
            return ReviewResult(
                summary=f"Skeptic verification evaluated {len(verdicts)} finding(s).",
                findings=[],
                verdicts=verdicts,
                output_log=(
                    f"MockRunner skeptic verify round {request.round_num}: "
                    f"{len(verdicts)} verdict(s)"
                ),
                duration_ms=duration_ms,
            )

        if request.review_mode == ReviewMode.POC_GENERATION:
            if scenario is not None and request.round_num in scenario.poc_proposals_by_round:
                proposals = list(scenario.poc_proposals_by_round[request.round_num])
                duration_ms = scenario.review_duration_ms
            else:
                proposals = []
                duration_ms = scenario.review_duration_ms if scenario is not None else 15
            return ReviewResult(
                summary=f"PoC generation produced {len(proposals)} proposal(s).",
                findings=[],
                poc_proposals=proposals,
                output_log=(
                    f"MockRunner poc generation round {request.round_num}: "
                    f"{len(proposals)} proposal(s)"
                ),
                duration_ms=duration_ms,
            )

        if scenario is None:
            return ReviewResult(
                summary="Independent review passed with 0 findings.",
                findings=[],
                output_log=f"MockRunner review round {request.round_num}: clean",
                duration_ms=25,
            )

        templates = scenario.findings_by_round.get(request.round_num, [])
        if request.review_mode == ReviewMode.SHARD:
            shard_files = {
                norm for raw in request.changed_files if (norm := _norm_rel_path(raw)) is not None
            }
            templates = [
                tpl
                for tpl in templates
                if (
                    _norm_rel_path(tpl.file_path) in shard_files
                    if tpl.file_path is not None
                    else request.shard_index in (None, 1)
                )
            ]

        shard_suffix = (
            f"-s{request.shard_index}"
            if request.review_mode == ReviewMode.SHARD and request.shard_index is not None
            else ""
        )
        findings = [
            ReviewFinding(
                id=f"{request.run_id}-r{request.round_num}{shard_suffix}-f{idx + 1}",
                run_id=request.run_id,
                round_num=request.round_num,
                severity=tpl.severity,
                category=tpl.category,
                file_path=tpl.file_path,
                line=tpl.line,
                title=tpl.title,
                detail=tpl.detail,
                evidence_trace=tpl.evidence_trace,
                spec_clause=tpl.spec_clause,
                origin_finding_id=tpl.origin_finding_id,
            )
            for idx, tpl in enumerate(templates)
        ]

        blocking = sum(1 for item in findings if item.severity.blocks_merge)
        summary = (
            f"Independent review reported {blocking} blocking finding(s)."
            if blocking
            else f"Independent review passed ({len(findings)} non-blocking note(s))."
        )
        return ReviewResult(
            summary=summary,
            findings=findings,
            output_log=f"MockRunner review round {request.round_num}: {len(findings)} finding(s)",
            duration_ms=scenario.review_duration_ms,
        )
