"""Deterministic zero-token `MockRunner` for offline workflows, demos, and integration tests."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from forgecruise.models import (
    CodeAnchor,
    CodingRequest,
    CodingResult,
    FindingSeverity,
    FindingVerificationVerdict,
    LedgerResolutionVerdict,
    Lesson,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    SpecContract,
)
from forgecruise.runners._protocol import DEFAULT_CODING_TIMEOUT_SEC, RunnerTimeoutError

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _norm_rel_path(path: str | None) -> str | None:
    if path is None:
        return None
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned or None


def _mock_template_matches_prior(tpl: MockFindingSpec, prior: ReviewFinding) -> bool:
    """Return True if a legacy `MockFindingSpec` represents the same blocking issue as `prior`."""
    if not tpl.severity.blocks_merge:
        return False
    if tpl.origin_finding_id and tpl.origin_finding_id in {prior.id, prior.origin_finding_id}:
        return True
    tpl_path = (_norm_rel_path(tpl.file_path) or "").lower()
    prior_path = (_norm_rel_path(prior.file_path) or "").lower()
    if tpl_path != prior_path:
        return False
    tpl_tokens = {t.lower() for t in _TOKEN_RE.findall(tpl.title)}
    prior_tokens = {t.lower() for t in _TOKEN_RE.findall(prior.title)}
    if tpl_tokens and tpl_tokens == prior_tokens:
        return True
    return tpl.title.strip().lower() == prior.title.strip().lower()


def _synthesize_worktree_anchor(request: ReviewRequest, prior: ReviewFinding) -> list[CodeAnchor]:
    """Build a real pinned `head` CodeAnchor from worktree files for default mock closure."""
    candidates: list[str] = []
    for raw in (prior.file_path, *request.delta_changed_files, *request.changed_files):
        norm = _norm_rel_path(raw)
        if norm and norm not in candidates:
            candidates.append(norm)

    for rel in candidates:
        full_path = request.worktree_path / rel
        if not full_path.is_file():
            continue
        try:
            lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        if not lines:
            continue
        chosen_idx: int | None = None
        if (
            prior.line is not None
            and 1 <= prior.line <= len(lines)
            and lines[prior.line - 1].strip()
        ):
            chosen_idx = prior.line
        if chosen_idx is None:
            for idx, line in enumerate(lines, start=1):
                if line.strip():
                    chosen_idx = idx
                    break
        if chosen_idx is not None:
            return [
                CodeAnchor(
                    side="head",
                    file_path=rel,
                    start_line=chosen_idx,
                    end_line=chosen_idx,
                    quote=lines[chosen_idx - 1],
                )
            ]
    return []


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
    changed_anchor: CodeAnchor | None = None
    impact_anchor: CodeAnchor | None = None


@dataclass
class MockScenario:
    """Scripted coding, autofix, and mode/stage/shard-aware review behavior for a Spec ID."""

    initial_files: dict[str, str] = field(default_factory=dict)
    autofix_files_by_round: dict[int, dict[str, str]] = field(default_factory=dict)
    findings_by_round: dict[int, list[MockFindingSpec]] = field(default_factory=dict)
    verifier_verdicts_by_round: dict[int, list[FindingVerificationVerdict]] = field(
        default_factory=dict
    )
    ledger_resolutions_by_round: dict[int, list[LedgerResolutionVerdict]] = field(
        default_factory=dict
    )
    delta_attack_findings_by_round: dict[int, list[MockFindingSpec]] = field(default_factory=dict)
    final_audit_findings: list[MockFindingSpec] = field(default_factory=list)
    final_audit_findings_by_round: dict[int, list[MockFindingSpec]] = field(default_factory=dict)
    final_audit_result: ReviewResult | None = None
    findings_by_shard: dict[tuple[int, int], list[MockFindingSpec]] = field(default_factory=dict)
    review_results_by_mode: dict[tuple[ReviewMode, int], ReviewResult] = field(default_factory=dict)
    review_results_by_stage: dict[tuple[str, ReviewMode, int], ReviewResult] = field(
        default_factory=dict
    )
    review_handler: Callable[[ReviewRequest], ReviewResult] | None = None
    coding_duration_ms: int = 45
    review_duration_ms: int = 30
    coding_timeouts_before_success: int = 0
    coding_timeout_writes_progress: bool = True
    coding_timeout_violates_boundary_path: str | None = None
    autofix_timeouts_by_round: dict[int, int] = field(default_factory=dict)


def _default_target_file(spec: SpecContract) -> str:
    safe_tag = spec.id.lower().replace("-", "_")
    if spec.allowed_paths:
        raw = spec.allowed_paths[0].strip()
        if raw.endswith("/"):
            dir_path = raw.rstrip("/")
            return f"{dir_path}/fc_{safe_tag}.py" if dir_path else f"fc_{safe_tag}.py"
        first = raw.rstrip("/")
        if first and Path(first).suffix:
            return first
        return f"{first}/fc_{safe_tag}.py" if first else f"app/fc_{safe_tag}.py"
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

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        """Write deterministic file edits into `request.worktree_path`."""
        _ = stop_event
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
                if request.round_num in scenario.autofix_files_by_round:
                    files_to_write = dict(scenario.autofix_files_by_round[request.round_num])
                else:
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

    def run_review(
        self,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        """Produce deterministic mode-, stage-, and shard-aware review outcomes (zero lessons)."""
        _ = stop_event
        with self._lock:
            self.review_calls.append(request)
        scenario = self.scenarios.get(request.spec.id)

        if scenario is not None:
            if scenario.review_handler is not None:
                return scenario.review_handler(request)
            if request.stage is not None:
                stage_key = (request.stage, request.review_mode, request.round_num)
                if stage_key in scenario.review_results_by_stage:
                    return scenario.review_results_by_stage[stage_key].model_copy(deep=True)
            mode_key = (request.review_mode, request.round_num)
            if mode_key in scenario.review_results_by_mode:
                return scenario.review_results_by_mode[mode_key].model_copy(deep=True)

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

        if request.review_mode == ReviewMode.LEDGER_AUDIT:
            duration_ms = scenario.review_duration_ms if scenario is not None else 20
            if scenario is not None and request.round_num in scenario.ledger_resolutions_by_round:
                resolutions = list(scenario.ledger_resolutions_by_round[request.round_num])
            else:
                round_templates = (
                    scenario.findings_by_round.get(request.round_num, [])
                    if scenario is not None
                    else []
                )
                resolutions = []
                for prior in request.prior_findings:
                    matched_tpl = next(
                        (
                            tpl
                            for tpl in round_templates
                            if _mock_template_matches_prior(tpl, prior)
                        ),
                        None,
                    )
                    if matched_tpl is not None:
                        resolutions.append(
                            LedgerResolutionVerdict(
                                finding_id=prior.id,
                                status="unresolved",
                                rationale="Prior blocking issue still present in round findings.",
                                still_blocking_detail=matched_tpl.detail or prior.detail,
                            )
                        )
                    else:
                        anchors = _synthesize_worktree_anchor(request, prior)
                        resolutions.append(
                            LedgerResolutionVerdict(
                                finding_id=prior.id,
                                status="resolved",
                                rationale="Verified resolved in pinned worktree content.",
                                anchors=anchors,
                            )
                        )
            return ReviewResult(
                summary=f"Ledger audit evaluated {len(resolutions)} prior finding(s).",
                findings=[],
                ledger_resolutions=resolutions,
                output_log=(
                    f"MockRunner ledger audit round {request.round_num}: "
                    f"{len(resolutions)} resolution(s)"
                ),
                duration_ms=duration_ms,
            )

        if request.review_mode == ReviewMode.FINAL_BLOCKER_AUDIT:
            duration_ms = scenario.review_duration_ms if scenario is not None else 25
            if scenario is not None and scenario.final_audit_result is not None:
                return scenario.final_audit_result.model_copy(deep=True)
            if scenario is not None:
                if request.round_num in scenario.final_audit_findings_by_round:
                    audit_templates = list(
                        scenario.final_audit_findings_by_round[request.round_num]
                    )
                else:
                    audit_templates = list(scenario.final_audit_findings)
                if request.shard_index is not None and (request.shard_total or 1) > 1:
                    shard_files = {
                        norm
                        for raw in request.changed_files
                        if (norm := _norm_rel_path(raw)) is not None
                    }
                    audit_templates = [
                        tpl
                        for tpl in audit_templates
                        if (
                            _norm_rel_path(tpl.file_path) in shard_files
                            if tpl.file_path is not None
                            else request.shard_index == 1
                        )
                    ]
            else:
                audit_templates = []
            sub_suffix = f"-fa{request.shard_index}" if request.shard_index is not None else "-fa"
            audit_findings = [
                ReviewFinding(
                    id=f"{request.run_id}-r{request.round_num}{sub_suffix}-f{idx + 1}",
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
                    changed_anchor=tpl.changed_anchor,
                    impact_anchor=tpl.impact_anchor,
                )
                for idx, tpl in enumerate(audit_templates)
            ]
            audit_blocking = sum(1 for item in audit_findings if item.severity.blocks_merge)
            audit_summary = (
                f"Final blocker audit reported {audit_blocking} blocking finding(s)."
                if audit_blocking
                else (
                    f"Final blocker audit passed ({len(audit_findings)} non-blocking note(s))."
                    if audit_findings
                    else "Final blocker audit passed with 0 findings."
                )
            )
            return ReviewResult(
                summary=audit_summary,
                findings=audit_findings,
                output_log=(
                    f"MockRunner final blocker audit round {request.round_num}: "
                    f"{len(audit_findings)} finding(s)"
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

        if (
            request.review_mode == ReviewMode.DELTA_ATTACK
            and request.round_num in scenario.delta_attack_findings_by_round
        ):
            templates = list(scenario.delta_attack_findings_by_round[request.round_num])
        elif (
            request.review_mode == ReviewMode.SHARD
            and request.shard_index is not None
            and (request.round_num, request.shard_index) in scenario.findings_by_shard
        ):
            templates = list(scenario.findings_by_shard[(request.round_num, request.shard_index)])
        else:
            templates = list(scenario.findings_by_round.get(request.round_num, []))
            if request.review_mode == ReviewMode.SHARD:
                shard_files = {
                    norm
                    for raw in request.changed_files
                    if (norm := _norm_rel_path(raw)) is not None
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
                changed_anchor=tpl.changed_anchor,
                impact_anchor=tpl.impact_anchor,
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
