"""Adversarial skeptic verifier verdict application (refute-only, never escalate)."""

from __future__ import annotations

from forgecruise.models import (
    FindingDisposition,
    FindingSeverity,
    FindingVerificationVerdict,
    ReviewFinding,
)
from forgecruise.review.sharding import _SEVERITY_RANK


def apply_skeptic_verdicts(
    findings: list[ReviewFinding],
    verdicts: list[FindingVerificationVerdict],
) -> list[ReviewFinding]:
    """Deterministically apply Skeptic Verifier verdicts with fail-safe preservation.

    - Matching `confirmed=False` refutes the finding (`REFUTED_BY_VERIFIER`), downgrading
      blocking findings to `MINOR` with `original_severity` preserved.
    - Matching `confirmed=True` with strictly lower `adjusted_severity` applies the
      downgrade with `original_severity` preserved; upward escalation is never allowed.
    - Findings absent from `verdicts` are preserved unchanged (fail-safe).
    - Unknown verdict `finding_id`s are ignored (never fabricate findings).
    """
    verdict_by_id: dict[str, FindingVerificationVerdict] = {}
    for entry in verdicts:
        verdict_by_id.setdefault(entry.finding_id, entry)

    processed: list[ReviewFinding] = []
    for finding in findings:
        verdict = verdict_by_id.get(finding.id)
        if verdict is None:
            processed.append(finding)
            continue

        rationale = verdict.rationale.strip()
        if not verdict.confirmed:
            if finding.severity.blocks_merge:
                processed.append(
                    finding.model_copy(
                        update={
                            "severity": FindingSeverity.MINOR,
                            "original_severity": finding.original_severity or finding.severity,
                            "disposition": FindingDisposition.REFUTED_BY_VERIFIER,
                            "disposition_reason": (
                                rationale or "Refuted by independent Skeptic Verifier."
                            ),
                        }
                    )
                )
            else:
                processed.append(
                    finding.model_copy(
                        update={
                            "disposition": FindingDisposition.REFUTED_BY_VERIFIER,
                            "disposition_reason": (
                                rationale or "Refuted by independent Skeptic Verifier."
                            ),
                        }
                    )
                )
            continue

        if (
            verdict.adjusted_severity is not None
            and _SEVERITY_RANK[verdict.adjusted_severity] < _SEVERITY_RANK[finding.severity]
        ):
            updates: dict[str, object] = {
                "severity": verdict.adjusted_severity,
                "original_severity": finding.original_severity or finding.severity,
            }
            if rationale:
                updates["disposition_reason"] = rationale
            processed.append(finding.model_copy(update=updates))
            continue

        processed.append(finding)

    return processed
