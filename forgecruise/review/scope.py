"""Frozen-delta scoping, issue ledger fingerprints, evidence check, and monotonic convergence."""

from __future__ import annotations

from forgecruise.models import (
    FindingDisposition,
    FindingSeverity,
    ReviewFinding,
)
from forgecruise.review.sharding import _normalize_rel_path, normalize_finding_fingerprint


def build_issue_ledger(findings: list[ReviewFinding]) -> list[ReviewFinding]:
    """Extract merge-blocking findings from the latest round as the frozen Issue Ledger."""
    if not findings:
        return []
    latest_round = max(item.round_num for item in findings)
    return [
        item for item in findings if item.round_num == latest_round and item.severity.blocks_merge
    ]


def _has_sufficient_evidence(finding: ReviewFinding) -> bool:
    """Return True if finding supplies a non-empty `evidence_trace` or explicit `file:line`."""
    if finding.evidence_trace.strip():
        return True
    norm_path = _normalize_rel_path(finding.file_path)
    return norm_path is not None and finding.line is not None


def _downgrade_missing_evidence(finding: ReviewFinding) -> ReviewFinding:
    return finding.model_copy(
        update={
            "severity": FindingSeverity.MINOR,
            "original_severity": finding.original_severity or finding.severity,
            "disposition": FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
            "disposition_reason": (
                "Blocking finding lacks both a non-empty evidence_trace and explicit "
                "file_path:line citation."
            ),
        }
    )


def enforce_evidence_requirement(findings: list[ReviewFinding]) -> list[ReviewFinding]:
    """Deterministically downgrade blocking findings lacking both evidence_trace and file:line."""
    processed: list[ReviewFinding] = []
    for finding in findings:
        if finding.severity.blocks_merge and not _has_sufficient_evidence(finding):
            processed.append(_downgrade_missing_evidence(finding))
        else:
            processed.append(finding)
    return processed


def enforce_frozen_delta_scope(
    findings: list[ReviewFinding],
    *,
    ledger: list[ReviewFinding],
    delta_changed_files: list[str],
    require_evidence_trace: bool = False,
) -> list[ReviewFinding]:
    """Enforce deterministic frozen-delta scope rules on Round >= 1 review findings.

    Keeps a blocking finding (`blocker`/`major`) blocking ONLY when:
    1. Its `origin_finding_id` matches a ledger finding ID or its normalized fingerprint
       matches an unresolved ledger finding (attaching `origin_finding_id` when matched); OR
    2. Its `file_path` is in `delta_changed_files`; OR
    3. Its `file_path` is `None` and the frozen ledger contains an unresolved fileless
       blocking finding.

    All other blocking findings are deterministically downgraded to `FindingSeverity.MINOR`
    with `original_severity` preserved and `disposition=FindingDisposition.DOWNGRADED_OUT_OF_SCOPE`.
    """
    blocking_ledger = [item for item in ledger if item.severity.blocks_merge]
    ledger_ids: set[str] = set()
    ledger_fp_to_id: dict[str, str] = {}
    has_fileless_ledger = False
    for item in blocking_ledger:
        ledger_ids.add(item.id)
        if item.origin_finding_id:
            ledger_ids.add(item.origin_finding_id)
        fp = normalize_finding_fingerprint(item)
        ledger_fp_to_id.setdefault(fp, item.id)
        if _normalize_rel_path(item.file_path) is None:
            has_fileless_ledger = True

    delta_files: set[str] = {
        norm for raw in delta_changed_files if (norm := _normalize_rel_path(raw)) is not None
    }

    processed: list[ReviewFinding] = []
    for finding in findings:
        if not finding.severity.blocks_merge:
            processed.append(finding)
            continue

        norm_path = _normalize_rel_path(finding.file_path)
        matched_by_id = bool(finding.origin_finding_id and finding.origin_finding_id in ledger_ids)
        matched_ledger_id = ledger_fp_to_id.get(normalize_finding_fingerprint(finding))
        in_delta = norm_path is not None and norm_path in delta_files
        fileless_allowed = norm_path is None and has_fileless_ledger

        candidate = finding
        if not matched_by_id and matched_ledger_id is not None:
            candidate = candidate.model_copy(update={"origin_finding_id": matched_ledger_id})

        in_scope = matched_by_id or (matched_ledger_id is not None) or in_delta or fileless_allowed
        if not in_scope:
            reason = (
                f"Out-of-scope blocking finding on untouched file '{norm_path}' during "
                "delta verification (not in issue ledger or delta_changed_files)."
                if norm_path is not None
                else (
                    "Out-of-scope fileless blocking finding during delta verification "
                    "(no fileless blocking item in frozen issue ledger)."
                )
            )
            processed.append(
                candidate.model_copy(
                    update={
                        "severity": FindingSeverity.MINOR,
                        "original_severity": candidate.original_severity or candidate.severity,
                        "disposition": FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
                        "disposition_reason": reason,
                    }
                )
            )
            continue

        if require_evidence_trace and not _has_sufficient_evidence(candidate):
            processed.append(_downgrade_missing_evidence(candidate))
            continue

        processed.append(candidate)

    return processed


def evaluate_convergence_progress(
    round_blocking_counts: list[int],
    round_fingerprints: list[set[str]],
    *,
    max_stagnant_rounds: int = 1,
) -> tuple[bool, str]:
    """Evaluate monotonic convergence and oscillation across review rounds.

    Returns `(is_converging, diagnostic_reason)`:
    - `(True, "")` when convergence is healthy or complete.
    - `(False, reason)` when blocking counts fail to decrease for `max_stagnant_rounds`
      consecutive autofix rounds, or when ping-pong oscillation occurs (an identical
      non-empty blocking fingerprint set repeats, or a previously resolved finding
      absent in round `r - 1` reappears in round `r`).
    """
    if len(round_blocking_counts) < 2:
        return True, ""
    if round_blocking_counts[-1] == 0:
        return True, ""

    if len(round_fingerprints) >= 2:
        latest_idx = len(round_fingerprints) - 1
        latest_fps = round_fingerprints[latest_idx]
        if latest_fps:
            for prev_idx, prev_fps in enumerate(round_fingerprints[:latest_idx]):
                if prev_fps == latest_fps:
                    return (
                        False,
                        (
                            f"Convergence guard tripped: identical blocking finding set "
                            f"({len(latest_fps)} finding(s)) repeated between round "
                            f"{prev_idx} and round {latest_idx}."
                        ),
                    )
            if latest_idx >= 2:
                earlier_fps: set[str] = set().union(*round_fingerprints[: latest_idx - 1])
                reappeared = (latest_fps & earlier_fps) - round_fingerprints[latest_idx - 1]
                if reappeared:
                    return (
                        False,
                        (
                            f"Convergence guard tripped: ping-pong oscillation detected "
                            f"({len(reappeared)} previously resolved finding(s) reappeared "
                            f"in round {latest_idx})."
                        ),
                    )

    stagnant_streak = 0
    for idx in range(len(round_blocking_counts) - 1, 0, -1):
        cur = round_blocking_counts[idx]
        prev = round_blocking_counts[idx - 1]
        if prev > 0 and cur >= prev:
            stagnant_streak += 1
        else:
            break

    if stagnant_streak >= max_stagnant_rounds:
        trajectory = " -> ".join(str(count) for count in round_blocking_counts)
        return (
            False,
            (
                f"Convergence guard tripped: blocking finding count failed to decrease "
                f"({trajectory}) for {stagnant_streak} consecutive autofix round(s)."
            ),
        )

    return True, ""
