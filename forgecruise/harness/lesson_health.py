"""Pure zero-subprocess read-only Lesson health engine and opt-in Git audit helper."""

from __future__ import annotations

import os
import re
import subprocess
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from forgecruise.config import LessonPolicyConfig
from forgecruise.harness.lessons import render_lesson_prompt_block
from forgecruise.models import (
    FindingDisposition,
    Lesson,
    LessonHealthFlag,
    LessonHealthSummary,
    LessonStatus,
    NeedsHumanGate,
    ReviewFinding,
    RunRecord,
    SpecContract,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    TimelineStep,
    validate_git_branch_name,
)
from forgecruise.projections import parse_iso_utc, pick_newer_iso
from forgecruise.workspace import match_repo_path_rule, paths_may_overlap

GitRunnerFn = Callable[[list[str], Path, float], subprocess.CompletedProcess[bytes]]

_MAX_CHURN_PATHSPECS = 200
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_DIRECT_GIT_PSEUDOREFS: frozenset[str] = frozenset(
    {
        "HEAD",
        "FETCH_HEAD",
        "ORIG_HEAD",
        "MERGE_HEAD",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "BISECT_HEAD",
    }
)

_AMBIENT_GIT_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_SUPER_PREFIX",
        "GIT_PREFIX",
        "GIT_CONFIG",
    }
)

_INJECTION_STEP_KINDS: frozenset[StepKind] = frozenset(
    {StepKind.CODING, StepKind.AUTOFIX, StepKind.RECOVERY}
)

_STEP_KIND_BY_NAME: dict[str, StepKind] = {kind.value: kind for kind in StepKind}

_STEP_KIND_CIRCUIT_BREAKER_KEY: dict[StepKind, str] = {
    StepKind.VERIFY: "gate:circuit_breaker:verify",
    StepKind.REVIEW: "gate:circuit_breaker:review",
    StepKind.MERGE: "gate:circuit_breaker:merge",
    StepKind.CODING: "gate:circuit_breaker:coding",
    StepKind.AUTOFIX: "gate:circuit_breaker:autofix",
    StepKind.PATH_CHECK: "gate:circuit_breaker:path_check",
    StepKind.PR_SYNC: "gate:circuit_breaker:pr_sync",
    StepKind.RECOVERY: "gate:circuit_breaker:recovery",
}


@dataclass(frozen=True)
class LessonGitAuditResult:
    """Opt-in Git glob-match and code-churn evidence for one Lesson."""

    matched_files_count: int | None = None
    unmatched_globs: list[str] = field(default_factory=list)
    churn_commits: int | None = None


def _build_git_clean_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build a non-interactive Git env stripping ambient `GIT_*` override variables."""
    source = os.environ if base_env is None else base_env
    clean: dict[str, str] = {}
    for key, value in source.items():
        if key in _AMBIENT_GIT_OVERRIDE_KEYS or key.startswith("GIT_CONFIG_"):
            continue
        clean[key] = value
    clean["GIT_TERMINAL_PROMPT"] = "0"
    return clean


def _validate_audit_ref(ref: str) -> str:
    """Validate a pinned Git ref or commit SHA, rejecting flag-like or malformed values."""
    cleaned = ref.strip()
    if not cleaned:
        raise ValueError("pinned_ref cannot be empty")
    if cleaned.startswith("-"):
        raise ValueError(f"pinned_ref cannot start with '-': {ref!r}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in cleaned):
        raise ValueError(f"pinned_ref contains invalid whitespace or control character: {ref!r}")
    return cleaned


def _default_git_runner(
    argv: list[str],
    repo_dir: Path,
    timeout_sec: float,
) -> subprocess.CompletedProcess[bytes]:
    run_argv = (
        [argv[0], "--no-optional-locks", *argv[1:]]
        if argv and argv[0] == "git" and "--no-optional-locks" not in argv
        else argv
    )
    return subprocess.run(
        run_argv,
        cwd=repo_dir,
        env=_build_git_clean_env(),
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout_sec,
        check=False,
    )


def resolve_lesson_audit_ref(
    repo_dir: Path,
    *,
    watch_branch: str | None = None,
    default_branch: str | None = None,
    git_runner: GitRunnerFn | None = None,
    timeout_sec: float = 10.0,
    allow_direct_ref: bool = False,
) -> str | None:
    """Resolve a target-specific commit SHA from watch/default refs in `repo_dir`.

    Tries `refs/remotes/origin/<watch_branch>` (and `refs/heads/<watch_branch>`, plus the
    raw ref when `allow_direct_ref=True`), then `refs/remotes/origin/<default_branch>`.
    Returns the verified commit SHA when present in `repo_dir`, or `None` to fall back
    cleanly to working-tree `HEAD` / `git ls-files`.
    """
    if not repo_dir.is_dir():
        return None

    candidates: list[str] = []

    def _add(ref: str) -> None:
        if ref not in candidates:
            candidates.append(ref)

    if watch_branch and watch_branch.strip():
        try:
            clean_watch = validate_git_branch_name(watch_branch, field_name="watch_branch")
        except ValueError:
            clean_watch = ""
        if clean_watch:
            if clean_watch.startswith("refs/") or (
                allow_direct_ref
                and (
                    clean_watch in _DIRECT_GIT_PSEUDOREFS
                    or bool(_HEX_SHA_RE.fullmatch(clean_watch))
                )
            ):
                _add(clean_watch)
            else:
                _add(f"refs/remotes/origin/{clean_watch}")
                _add(f"refs/heads/{clean_watch}")
                if allow_direct_ref:
                    _add(clean_watch)

    if default_branch and default_branch.strip():
        try:
            clean_default = validate_git_branch_name(default_branch, field_name="default_branch")
        except ValueError:
            clean_default = ""
        if clean_default:
            if clean_default.startswith("refs/"):
                _add(clean_default)
            else:
                _add(f"refs/remotes/origin/{clean_default}")

    if not candidates:
        return None

    runner = git_runner or _default_git_runner
    base_git = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    for candidate in candidates:
        try:
            proc = runner(
                [*base_git, "rev-parse", "--verify", f"{candidate}^{{commit}}"],
                repo_dir,
                timeout_sec,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode == 0:
            raw_sha = proc.stdout.decode("utf-8", errors="replace").strip()
            try:
                return _validate_audit_ref(raw_sha)
            except ValueError:
                continue
    return None


def collect_lesson_git_audit(
    repo_dir: Path,
    lessons: Sequence[Lesson],
    *,
    policy: LessonPolicyConfig | None = None,
    git_runner: GitRunnerFn | None = None,
    timeout_sec: float = 10.0,
    pinned_ref: str | None = None,
) -> dict[str, LessonGitAuditResult]:
    """Explicit opt-in Git glob coverage and code-churn audit (never invoked on hot HTTP paths)."""
    if not lessons:
        return {}
    eff_policy = policy or LessonPolicyConfig()
    runner = git_runner or _default_git_runner
    base_git = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]

    clean_ref: str | None = None
    if pinned_ref is not None and pinned_ref.strip():
        clean_ref = _validate_audit_ref(pinned_ref)

    used_pinned_ref = False
    ls_proc: subprocess.CompletedProcess[bytes] | None = None
    if clean_ref is not None:
        try:
            pinned_proc = runner(
                [*base_git, "ls-tree", "-r", "-z", "--name-only", clean_ref],
                repo_dir,
                timeout_sec,
            )
        except (OSError, subprocess.SubprocessError):
            return {}
        if pinned_proc.returncode == 0:
            ls_proc = pinned_proc
            used_pinned_ref = True

    if ls_proc is None:
        try:
            ls_proc = runner([*base_git, "ls-files", "-z"], repo_dir, timeout_sec)
        except (OSError, subprocess.SubprocessError):
            return {}
        if ls_proc.returncode != 0:
            return {}

    tracked_files = [
        entry.decode("utf-8", errors="replace") for entry in ls_proc.stdout.split(b"\x00") if entry
    ]
    audit_rev = clean_ref if (used_pinned_ref and clean_ref is not None) else "HEAD"

    results: dict[str, LessonGitAuditResult] = {}
    since_arg = f"--since={eff_policy.churn_window_days}.days.ago"

    for lesson in lessons:
        clean_globs = [g.strip() for g in lesson.path_globs if g.strip()]
        matched_set: set[str] = set()
        unmatched_globs: list[str] = []

        for glob in clean_globs:
            if glob == "**":
                if tracked_files:
                    matched_set.update(tracked_files)
                else:
                    unmatched_globs.append(glob)
                continue
            glob_hits = [rel for rel in tracked_files if match_repo_path_rule(rel, glob)]
            if glob_hits:
                matched_set.update(glob_hits)
            else:
                unmatched_globs.append(glob)

        matched_files = sorted(matched_set)
        matched_count = len(matched_files)

        churn_commits: int | None = 0
        if matched_count > 0:
            if "**" in clean_globs:
                rev_argv = [*base_git, "rev-list", "--count", since_arg, audit_rev]
            else:
                rev_argv = [
                    *base_git,
                    "rev-list",
                    "--count",
                    since_arg,
                    audit_rev,
                    "--",
                    *matched_files[:_MAX_CHURN_PATHSPECS],
                ]
            try:
                rev_proc = runner(rev_argv, repo_dir, timeout_sec)
            except (OSError, subprocess.SubprocessError):
                churn_commits = None
            else:
                if rev_proc.returncode == 0:
                    raw_count = rev_proc.stdout.decode("utf-8", errors="replace").strip()
                    churn_commits = int(raw_count) if raw_count.isdigit() else None
                else:
                    churn_commits = None

        results[lesson.id] = LessonGitAuditResult(
            matched_files_count=matched_count,
            unmatched_globs=unmatched_globs,
            churn_commits=churn_commits,
        )
    return results


def _is_completed_review_step(step: TimelineStep) -> bool:
    """Return True strictly for completed `REVIEW` steps (`PASSED` or `REVIEW_BLOCKED`)."""
    if step.kind != StepKind.REVIEW:
        return False
    if step.status == StepStatus.PASSED:
        return True
    return (
        step.status == StepStatus.FAILED
        and step.outcome_code == StepOutcomeCode.REVIEW_BLOCKED.value
    )


def _target_step_kinds_for_anchors(step_keys: set[str], gate_keys: set[str]) -> set[StepKind]:
    """Derive relevant timeline `StepKind`s for verify/gate cluster-key anchors."""
    kinds: set[StepKind] = set()
    for sk in step_keys:
        parts = sk.split(":")
        if len(parts) >= 2 and parts[1] in _STEP_KIND_BY_NAME:
            kinds.add(_STEP_KIND_BY_NAME[parts[1]])
    for gk in gate_keys:
        if gk == "gate:path_boundary_violation":
            kinds.add(StepKind.PATH_CHECK)
        elif gk.startswith("gate:circuit_breaker:"):
            suffix = gk[len("gate:circuit_breaker:") :]
            if suffix in _STEP_KIND_BY_NAME:
                kinds.add(_STEP_KIND_BY_NAME[suffix])
            else:
                kinds.add(StepKind.VERIFY)
    return kinds or {StepKind.VERIFY}


def _finding_matches_review_anchors(finding: ReviewFinding, review_cats: set[str]) -> bool:
    """Return True iff `finding` is active, merge-blocking, and matches `review_cats`."""
    if finding.disposition != FindingDisposition.ACTIVE or not finding.severity.blocks_merge:
        return False
    return finding.category.strip().lower() in review_cats


def _step_matches_vg_anchors(
    step: TimelineStep,
    step_keys: set[str],
    gate_keys: set[str],
) -> bool:
    """Return True iff failed `step` matches a `step:*` or `gate:path_boundary_violation` anchor."""
    if step.status != StepStatus.FAILED:
        return False
    outcome = (step.outcome_code or "").strip().lower() or "unknown"
    if f"step:{step.kind.value}:{outcome}" in step_keys:
        return True
    return bool(step.kind == StepKind.PATH_CHECK and "gate:path_boundary_violation" in gate_keys)


def _run_gate_matches_anchors(
    run: RunRecord,
    run_steps: Sequence[TimelineStep],
    gate_keys: set[str],
    *,
    after_idx: int | None = None,
) -> bool:
    """Return True iff `run.needs_human_gate` matches a `gate:*` anchor (post-injection if set)."""
    if not gate_keys or run.needs_human_gate is None:
        return False
    if after_idx is not None:
        failed_indices = [idx for idx, s in enumerate(run_steps) if s.status == StepStatus.FAILED]
        if failed_indices and failed_indices[-1] < after_idx:
            return False
    if run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION:
        return "gate:path_boundary_violation" in gate_keys
    if run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED:
        failed_steps = [s for s in run_steps if s.status == StepStatus.FAILED]
        cb_key = (
            _STEP_KIND_CIRCUIT_BREAKER_KEY.get(
                failed_steps[-1].kind, "gate:circuit_breaker:unknown"
            )
            if failed_steps
            else "gate:circuit_breaker:unknown"
        )
        return cb_key in gate_keys
    return False


def _ambiguous_review_rounds_for_injection(
    run_steps: Sequence[TimelineStep],
    *,
    first_inject_idx: int,
    r_inject: int,
    lesson_id: str,
) -> set[int]:
    """Identify same-round review retries whose findings cannot be causally attributed."""
    ambiguous: set[int] = set()
    # Any REVIEW at `r_inject` strictly before `first_inject_idx` makes `r_inject` ambiguous
    # because `ReviewFinding` is keyed by `round_num` rather than `step_id`.
    for idx, step in enumerate(run_steps):
        if idx < first_inject_idx and step.kind == StepKind.REVIEW and step.round_num == r_inject:
            ambiguous.add(r_inject)
            break

    # If a round >= r_inject has multiple REVIEW steps interleaved with a non-injected
    # coding/autofix/recovery step at the same round, mark that round ambiguous as well.
    review_indices_by_round: dict[int, list[int]] = defaultdict(list)
    for idx, step in enumerate(run_steps):
        if step.kind == StepKind.REVIEW and step.round_num >= r_inject:
            review_indices_by_round[step.round_num].append(idx)
    for rnd, rev_indices in review_indices_by_round.items():
        if len(rev_indices) <= 1:
            continue
        has_uninjected_coding = any(
            step.round_num == rnd
            and step.kind in _INJECTION_STEP_KINDS
            and lesson_id not in step.lessons_injected
            for step in run_steps
        )
        if has_uninjected_coding:
            ambiguous.add(rnd)
    return ambiguous


def _strict_shadow_scope_matches(
    lesson: Lesson,
    run: RunRecord,
    spec: SpecContract,
) -> bool:
    """Strict shadow-retirement scope match; NEVER falls through to match-all when empty."""
    clean_globs = [g.strip() for g in lesson.path_globs if g.strip()]
    if not clean_globs:
        return False
    clean_changed = [f.strip() for f in run.changed_files if f.strip()]
    if clean_changed:
        if "**" in clean_globs:
            return True
        return any(match_repo_path_rule(rel, glob) for rel in clean_changed for glob in clean_globs)
    clean_allowed = [p.strip() for p in spec.allowed_paths if p.strip()]
    if clean_allowed:
        if "**" in clean_globs:
            return True
        return paths_may_overlap(clean_allowed, clean_globs)
    # Both `run.changed_files` and `spec.allowed_paths` are empty/unknown: never match-all.
    return False


def compute_lesson_health(
    *,
    lessons: Sequence[Lesson],
    runs: Sequence[RunRecord],
    steps: Sequence[TimelineStep] = (),
    findings: Sequence[ReviewFinding] = (),
    specs_by_id: Mapping[str, SpecContract] | None = None,
    policy: LessonPolicyConfig | None = None,
    project_id: str | None = None,
    evidence_scope: Literal["project", "owner_filtered", "unavailable"] = "project",
    git_audit_by_lesson: Mapping[str, LessonGitAuditResult] | None = None,
    now: datetime | None = None,
) -> list[LessonHealthSummary]:
    """Compute pure zero-subprocess read-only health metrics and flags for every Lesson."""
    if not lessons:
        return []

    eff_policy = policy or LessonPolicyConfig()
    now_dt = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    specs_lookup: dict[str, SpecContract] = {
        k.strip().upper(): v for k, v in (specs_by_id or {}).items() if k.strip()
    }

    # Deduplicate runs strictly by `(project_id, run_id)`.
    unique_runs: list[tuple[tuple[str, str], RunRecord]] = []
    seen_run_keys: set[tuple[str, str]] = set()
    distinct_projects: set[str] = set()
    for run in runs:
        eff_proj = (run.project_id or project_id or "").strip()
        rkey = (eff_proj, run.id)
        if rkey in seen_run_keys:
            continue
        seen_run_keys.add(rkey)
        distinct_projects.add(eff_proj)
        unique_runs.append((rkey, run))

    single_proj = next(iter(distinct_projects)) if len(distinct_projects) == 1 else None

    steps_by_run: dict[tuple[str, str], list[TimelineStep]] = defaultdict(list)
    for step in steps:
        skey = (single_proj, step.run_id) if single_proj is not None else ("", step.run_id)
        if skey in seen_run_keys:
            steps_by_run[skey].append(step)
    for step_list in steps_by_run.values():
        if len(step_list) > 1 and any(s.seq > 0 for s in step_list):
            step_list.sort(key=lambda s: (s.seq, s.started_at, s.id))

    findings_by_run: dict[tuple[str, str], list[ReviewFinding]] = defaultdict(list)
    for finding in findings:
        f_proj = (finding.project_id or "").strip()
        if f_proj:
            fkey = (f_proj, finding.run_id)
        elif single_proj is not None:
            fkey = (single_proj, finding.run_id)
        else:
            fkey = ("", finding.run_id)
        if fkey in seen_run_keys:
            findings_by_run[fkey].append(finding)

    run_started_dts: dict[tuple[str, str], datetime | None] = {
        rkey: parse_iso_utc(run.started_at) for rkey, run in unique_runs
    }

    summaries: list[LessonHealthSummary] = []

    for lesson in lessons:
        eff_lesson_proj = lesson.project_id if lesson.project_id is not None else project_id
        prompt_bytes = len(render_lesson_prompt_block(lesson).encode("utf-8"))

        target_cats = {c.strip().lower() for c in lesson.target_categories if c.strip()}
        review_cluster_cats = {
            k[len("review:") :].strip().lower()
            for k in lesson.target_cluster_keys
            if k.strip().lower().startswith("review:") and k[len("review:") :].strip()
        }
        all_review_cats = target_cats | review_cluster_cats
        step_keys = {
            k.strip().lower()
            for k in lesson.target_cluster_keys
            if k.strip().lower().startswith("step:")
        }
        gate_keys = {
            k.strip().lower()
            for k in lesson.target_cluster_keys
            if k.strip().lower().startswith("gate:")
        }

        has_review_anchor = bool(all_review_cats)
        has_vg_anchor = bool(step_keys or gate_keys)
        is_anchored = has_review_anchor or has_vg_anchor
        attribution_mode: Literal["anchored", "unanchored"] = (
            "anchored" if is_anchored else "unanchored"
        )
        vg_target_kinds = _target_step_kinds_for_anchors(step_keys, gate_keys)

        inject_runs_count = 0
        reviewed_inject_runs_count = 0
        recurrence_runs_raw = 0
        last_injected_at: str | None = None

        post_deprecate_runs_count = 0
        post_deprecate_rebounds_raw = 0
        deprecated_dt = (
            parse_iso_utc(lesson.deprecated_at)
            if lesson.status == LessonStatus.DEPRECATED
            else None
        )

        if evidence_scope != "unavailable":
            for rkey, run in unique_runs:
                rsteps: Sequence[TimelineStep] = steps_by_run.get(rkey, [])
                rfindings: Sequence[ReviewFinding] = findings_by_run.get(rkey, [])

                inject_indices = [
                    idx
                    for idx, step in enumerate(rsteps)
                    if step.kind in _INJECTION_STEP_KINDS and lesson.id in step.lessons_injected
                ]
                has_any_exposure = bool(inject_indices) or (lesson.id in run.lessons_used)

                if has_any_exposure:
                    inject_runs_count += 1
                    if inject_indices:
                        for idx in inject_indices:
                            last_injected_at = pick_newer_iso(
                                last_injected_at, rsteps[idx].started_at
                            )
                    else:
                        last_injected_at = pick_newer_iso(last_injected_at, run.started_at)

                    # Only runs with step-level injection evidence enter observed counts/rates.
                    if inject_indices:
                        first_idx = inject_indices[0]
                        r_inject = rsteps[first_idx].round_num
                        ambiguous_rounds = _ambiguous_review_rounds_for_injection(
                            rsteps,
                            first_inject_idx=first_idx,
                            r_inject=r_inject,
                            lesson_id=lesson.id,
                        )
                        valid_review_rounds = {
                            step.round_num
                            for idx, step in enumerate(rsteps)
                            if idx > first_idx
                            and step.round_num >= r_inject
                            and _is_completed_review_step(step)
                            and step.round_num not in ambiguous_rounds
                        }
                        post_steps = [
                            (idx, step)
                            for idx, step in enumerate(rsteps)
                            if idx >= first_idx and step.round_num >= r_inject
                        ]
                        has_vg_obs = has_vg_anchor and (
                            any(
                                step.kind in vg_target_kinds
                                and step.status in {StepStatus.PASSED, StepStatus.FAILED}
                                for _idx, step in post_steps
                            )
                            or _run_gate_matches_anchors(
                                run, rsteps, gate_keys, after_idx=first_idx
                            )
                        )

                        if has_review_anchor and has_vg_anchor:
                            observed = bool(valid_review_rounds) or has_vg_obs
                        elif has_vg_anchor:
                            observed = has_vg_obs
                        else:
                            observed = bool(valid_review_rounds)

                        if observed:
                            reviewed_inject_runs_count += 1
                            if is_anchored:
                                rev_recurred = bool(
                                    has_review_anchor
                                    and valid_review_rounds
                                    and any(
                                        f.round_num in valid_review_rounds
                                        and _finding_matches_review_anchors(f, all_review_cats)
                                        for f in rfindings
                                    )
                                )
                                vg_recurred = bool(
                                    has_vg_anchor
                                    and has_vg_obs
                                    and (
                                        any(
                                            _step_matches_vg_anchors(step, step_keys, gate_keys)
                                            for _idx, step in post_steps
                                        )
                                        or _run_gate_matches_anchors(
                                            run, rsteps, gate_keys, after_idx=first_idx
                                        )
                                    )
                                )
                                if rev_recurred or vg_recurred:
                                    recurrence_runs_raw += 1

                # Strict shadow-retirement eligibility for DEPRECATED lessons.
                elif lesson.status == LessonStatus.DEPRECATED and deprecated_dt is not None:
                    run_dt = run_started_dts.get(rkey)
                    if run_dt is None or run_dt <= deprecated_dt:
                        continue
                    spec = specs_lookup.get(run.spec_id.strip().upper())
                    if spec is None or spec.kind not in lesson.applies_to_kinds:
                        continue
                    if not _strict_shadow_scope_matches(lesson, run, spec):
                        continue

                    has_completed_rev = any(_is_completed_review_step(s) for s in rsteps)
                    has_completed_vg = has_vg_anchor and (
                        any(
                            s.kind in vg_target_kinds
                            and s.status in {StepStatus.PASSED, StepStatus.FAILED}
                            for s in rsteps
                        )
                        or _run_gate_matches_anchors(run, rsteps, gate_keys)
                    )
                    if has_review_anchor and has_vg_anchor:
                        obs_ok = has_completed_rev or has_completed_vg
                    elif has_vg_anchor:
                        obs_ok = has_completed_vg
                    else:
                        obs_ok = has_completed_rev
                    if not obs_ok:
                        continue

                    post_deprecate_runs_count += 1
                    if is_anchored:
                        rev_rebound = bool(
                            has_review_anchor
                            and any(
                                _finding_matches_review_anchors(f, all_review_cats)
                                for f in rfindings
                            )
                        )
                        vg_rebound = bool(
                            has_vg_anchor
                            and (
                                any(
                                    _step_matches_vg_anchors(s, step_keys, gate_keys)
                                    for s in rsteps
                                )
                                or _run_gate_matches_anchors(run, rsteps, gate_keys)
                            )
                        )
                        if rev_rebound or vg_rebound:
                            post_deprecate_rebounds_raw += 1

        if is_anchored and reviewed_inject_runs_count > 0 and evidence_scope != "unavailable":
            recurrence_runs_count: int | None = recurrence_runs_raw
            reviewed_without_recurrence_count: int | None = (
                reviewed_inject_runs_count - recurrence_runs_raw
            )
            recurrence_rate: float | None = round(
                recurrence_runs_raw / reviewed_inject_runs_count, 4
            )
        else:
            recurrence_runs_count = None
            reviewed_without_recurrence_count = None
            recurrence_rate = None

        post_deprecate_recurrences: int | None = (
            post_deprecate_rebounds_raw
            if (
                lesson.status == LessonStatus.DEPRECATED
                and is_anchored
                and evidence_scope != "unavailable"
                and post_deprecate_runs_count > 0
            )
            else None
        )

        git_audit = (git_audit_by_lesson or {}).get(lesson.id)
        matched_files_count = git_audit.matched_files_count if git_audit is not None else None
        unmatched_globs = list(git_audit.unmatched_globs) if git_audit is not None else []
        churn_commits = git_audit.churn_commits if git_audit is not None else None

        flags: list[LessonHealthFlag] = []

        if lesson.status != LessonStatus.ARCHIVED:
            if matched_files_count is not None:
                if matched_files_count == 0:
                    flags.append(LessonHealthFlag.GLOB_ZERO_MATCH)
                elif unmatched_globs:
                    flags.append(LessonHealthFlag.GLOB_PARTIAL_MISS)
            if churn_commits is not None and churn_commits >= eff_policy.high_churn_commits:
                flags.append(LessonHealthFlag.HIGH_CODE_CHURN)

        if lesson.status == LessonStatus.CANDIDATE:
            created_dt = parse_iso_utc(lesson.created_at)
            if (
                created_dt is not None
                and (now_dt - created_dt).total_seconds() >= eff_policy.candidate_stale_days * 86400
            ):
                flags.append(LessonHealthFlag.CANDIDATE_STALE)

        if lesson.status == LessonStatus.ACTIVE:
            if lesson.review_after_days is not None:
                ref_dt = (
                    parse_iso_utc(lesson.last_validated_at)
                    or parse_iso_utc(lesson.updated_at)
                    or parse_iso_utc(lesson.created_at)
                )
                if (
                    ref_dt is not None
                    and (now_dt - ref_dt).total_seconds() >= lesson.review_after_days * 86400
                ):
                    flags.append(LessonHealthFlag.REVIEW_DUE)

            if evidence_scope == "project":
                if inject_runs_count == 0:
                    created_dt = parse_iso_utc(lesson.created_at)
                    eligible_runs = 0
                    for rkey, _run in unique_runs:
                        r_dt = run_started_dts[rkey]
                        if r_dt is None or created_dt is None or r_dt >= created_dt:
                            eligible_runs += 1
                    if eligible_runs >= eff_policy.dormant_min_runs:
                        flags.append(LessonHealthFlag.DORMANT)
                else:
                    last_inj_dt = parse_iso_utc(last_injected_at)
                    if last_inj_dt is not None:
                        runs_since_inj = 0
                        for rkey, _run in unique_runs:
                            r_dt = run_started_dts[rkey]
                            if r_dt is not None and r_dt > last_inj_dt:
                                runs_since_inj += 1
                        if runs_since_inj >= eff_policy.dormant_min_runs:
                            flags.append(LessonHealthFlag.DORMANT)

            if (
                is_anchored
                and evidence_scope != "unavailable"
                and reviewed_inject_runs_count >= eff_policy.ineffective_min_injections
                and recurrence_rate is not None
                and recurrence_rate >= eff_policy.ineffective_recurrence_rate
            ):
                flags.append(LessonHealthFlag.INEFFECTIVE)

            if (
                is_anchored
                and evidence_scope == "project"
                and reviewed_inject_runs_count >= eff_policy.graduation_min_injections
                and recurrence_runs_count == 0
            ):
                flags.append(LessonHealthFlag.GRADUATION_READY)

        if lesson.status == LessonStatus.DEPRECATED:
            if (
                is_anchored
                and evidence_scope != "unavailable"
                and post_deprecate_recurrences is not None
                and post_deprecate_recurrences >= 1
            ):
                flags.append(LessonHealthFlag.DEPRECATED_REBOUND)
            elif (
                is_anchored
                and deprecated_dt is not None
                and evidence_scope == "project"
                and post_deprecate_runs_count >= eff_policy.deprecation_observation_runs
                and post_deprecate_recurrences == 0
            ):
                flags.append(LessonHealthFlag.DEPRECATED_SAFE_TO_ARCHIVE)

        summaries.append(
            LessonHealthSummary(
                lesson_id=lesson.id,
                project_id=eff_lesson_proj,
                status=lesson.status,
                attribution_mode=attribution_mode,
                evidence_scope=evidence_scope,
                inject_runs_count=inject_runs_count,
                reviewed_inject_runs_count=reviewed_inject_runs_count,
                reviewed_without_recurrence_count=reviewed_without_recurrence_count,
                recurrence_runs_count=recurrence_runs_count,
                recurrence_rate=recurrence_rate,
                post_deprecate_runs_count=post_deprecate_runs_count,
                post_deprecate_recurrences=post_deprecate_recurrences,
                last_injected_at=last_injected_at,
                prompt_bytes=prompt_bytes,
                matched_files_count=matched_files_count,
                unmatched_globs=unmatched_globs,
                churn_commits=churn_commits,
                flags=flags,
            )
        )

    return summaries
