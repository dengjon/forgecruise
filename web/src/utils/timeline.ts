import type { ReviewFinding, TimelineStep } from "../api/client";
import { computeElapsedMs } from "./format";

export type FindingDelta = NonNullable<ReviewFinding["delta"]>;

export interface RoundSeverityCounts {
  blocker: number;
  major: number;
  minor: number;
  nit: number;
  filtered: number;
}

export interface RoundGroup {
  roundNum: number;
  steps: TimelineStep[];
  primarySteps: TimelineStep[];
  microSteps: TimelineStep[];
  findings: ReviewFinding[];
  durationMs: number;
  status: TimelineStep["status"];
  severityCounts: RoundSeverityCounts;
}

export interface WaterfallSegment {
  id: string;
  roundNum: number;
  kind: TimelineStep["kind"];
  label: string;
  durationMs: number;
  percent: number;
  status: TimelineStep["status"];
}

const MICRO_STEP_KINDS = new Set<TimelineStep["kind"]>([
  "path_check",
  "pr_sync",
]);

const FILTERED_DISPOSITIONS = new Set<string>([
  "downgraded_out_of_scope",
  "refuted_by_verifier",
]);

function sanitizeDurationMs(raw: number | null | undefined): number {
  if (raw == null || !Number.isFinite(raw) || raw <= 0) {
    return 0;
  }
  return raw;
}

export function isMicroStep(step: Pick<TimelineStep, "kind">): boolean {
  return MICRO_STEP_KINDS.has(step.kind);
}

export function isFilteredDisposition(
  disposition: string | null | undefined,
): boolean {
  if (!disposition) return false;
  return FILTERED_DISPOSITIONS.has(disposition);
}

export function isUnresolvedOrRecurred(
  finding: Pick<ReviewFinding, "delta" | "disposition">,
): boolean {
  if (isFilteredDisposition(finding.disposition)) return false;
  if (finding.delta === "fixed") return false;
  return (
    finding.delta === "open" ||
    finding.delta === "new" ||
    finding.delta === "recurred" ||
    finding.delta === "escalated" ||
    finding.delta == null
  );
}

export function effectiveStepDurationMs(
  step: Pick<TimelineStep, "duration_ms" | "status" | "started_at">,
  nowMs?: number,
): number {
  const recorded = sanitizeDurationMs(step.duration_ms);
  if (step.status === "running") {
    const elapsed = computeElapsedMs(step.started_at, nowMs);
    if (elapsed != null && Number.isFinite(elapsed)) {
      return Math.max(recorded, sanitizeDurationMs(elapsed));
    }
  }
  return recorded;
}

function deriveRoundStatus(
  steps: TimelineStep[],
  findings: ReviewFinding[],
): TimelineStep["status"] {
  if (steps.some((step) => step.status === "running")) return "running";
  if (steps.some((step) => step.status === "failed")) return "failed";
  if (steps.some((step) => step.status === "passed")) return "passed";
  if (steps.length > 0) return steps[steps.length - 1].status;

  const hasActiveBlocking = findings.some(
    (finding) =>
      !isFilteredDisposition(finding.disposition) &&
      (finding.severity === "blocker" || finding.severity === "major"),
  );
  return hasActiveBlocking ? "failed" : "passed";
}

/**
 * Group TimelineStep[] and backend-annotated ReviewFinding[] by `round_num`,
 * separating primary execution steps from verification micro-steps (`path_check`,
 * `pr_sync`), while preserving chronological step order inside each round.
 */
export function groupTimelineByRound(
  steps: TimelineStep[],
  findings: ReviewFinding[],
  nowMs?: number,
): RoundGroup[] {
  const stepsByRound = new Map<number, TimelineStep[]>();
  const findingsByRound = new Map<number, ReviewFinding[]>();
  const roundNumbers = new Set<number>();

  for (const step of steps) {
    const round = step.round_num ?? 0;
    roundNumbers.add(round);
    const list = stepsByRound.get(round) ?? [];
    list.push(step);
    stepsByRound.set(round, list);
  }

  for (const finding of findings) {
    const round = finding.round_num ?? 0;
    roundNumbers.add(round);
    const list = findingsByRound.get(round) ?? [];
    list.push(finding);
    findingsByRound.set(round, list);
  }

  const orderedRounds = Array.from(roundNumbers).sort((a, b) => a - b);

  return orderedRounds.map((roundNum) => {
    const roundSteps = stepsByRound.get(roundNum) ?? [];
    const primarySteps: TimelineStep[] = [];
    const microSteps: TimelineStep[] = [];
    let durationMs = 0;

    for (const step of roundSteps) {
      durationMs += effectiveStepDurationMs(step, nowMs);
      if (isMicroStep(step)) {
        microSteps.push(step);
      } else {
        primarySteps.push(step);
      }
    }

    const roundFindings = findingsByRound.get(roundNum) ?? [];
    const severityCounts: RoundSeverityCounts = {
      blocker: 0,
      major: 0,
      minor: 0,
      nit: 0,
      filtered: 0,
    };

    for (const finding of roundFindings) {
      if (isFilteredDisposition(finding.disposition)) {
        severityCounts.filtered += 1;
      } else if (finding.severity === "blocker") {
        severityCounts.blocker += 1;
      } else if (finding.severity === "major") {
        severityCounts.major += 1;
      } else if (finding.severity === "minor") {
        severityCounts.minor += 1;
      } else {
        severityCounts.nit += 1;
      }
    }

    return {
      roundNum,
      steps: roundSteps,
      primarySteps,
      microSteps,
      findings: roundFindings,
      durationMs,
      status: deriveRoundStatus(roundSteps, roundFindings),
      severityCounts,
    };
  });
}

function normalizePercentages(
  items: Array<Omit<WaterfallSegment, "percent">>,
): WaterfallSegment[] {
  if (items.length === 0) return [];

  const totalDuration = items.reduce(
    (sum, seg) => sum + sanitizeDurationMs(seg.durationMs),
    0,
  );

  if (totalDuration <= 0) {
    const equalShare = 100 / items.length;
    return items.map((seg) => ({
      ...seg,
      durationMs: 0,
      percent: equalShare,
    }));
  }

  // Assign a tiny positive display weight only to zero-duration running steps so
  // they remain visible while keeping the sum of all segment widths exactly 100%.
  const minRunningWeight = totalDuration * 0.02;
  const weights = items.map((seg) => {
    const dur = sanitizeDurationMs(seg.durationMs);
    if (dur > 0) return dur;
    return seg.status === "running" ? minRunningWeight : 0;
  });
  const totalWeight = weights.reduce((sum, w) => sum + w, 0);
  if (totalWeight <= 0) {
    const equalShare = 100 / items.length;
    return items.map((seg) => ({
      ...seg,
      durationMs: sanitizeDurationMs(seg.durationMs),
      percent: equalShare,
    }));
  }

  return items.map((seg, idx) => ({
    ...seg,
    durationMs: sanitizeDurationMs(seg.durationMs),
    percent: (weights[idx] / totalWeight) * 100,
  }));
}

/**
 * Build horizontal stage latency waterfall segments across rounds from primary
 * steps, falling back to aggregate stage totals when step-level timings are
 * unavailable. Segment percentages are strictly finite and sum to 100% without
 * overflowing on parallel steps or producing NaN on zero/empty durations.
 */
export function buildWaterfallSegments(
  steps: TimelineStep[],
  fallbackStages: {
    codingMs: number;
    reviewMs: number;
    autofixMs: number;
    verifyMs: number;
  },
  nowMs?: number,
): WaterfallSegment[] {
  const primary = steps.filter((step) => !isMicroStep(step));
  const rawSegments = primary
    .map((step) => ({
      id: step.id,
      roundNum: step.round_num ?? 0,
      kind: step.kind,
      label: `r${step.round_num ?? 0} ${step.kind}`,
      durationMs: effectiveStepDurationMs(step, nowMs),
      status: step.status,
    }))
    .filter((seg) => seg.durationMs > 0 || seg.status === "running");

  if (rawSegments.length > 0) {
    return normalizePercentages(rawSegments);
  }

  const allStages: Array<Omit<WaterfallSegment, "percent">> = [
    {
      id: "stage-coding",
      roundNum: 0,
      kind: "coding",
      label: "coding",
      durationMs: sanitizeDurationMs(fallbackStages.codingMs),
      status: "passed",
    },
    {
      id: "stage-review",
      roundNum: 0,
      kind: "review",
      label: "review",
      durationMs: sanitizeDurationMs(fallbackStages.reviewMs),
      status: "passed",
    },
    {
      id: "stage-autofix",
      roundNum: 0,
      kind: "autofix",
      label: "autofix",
      durationMs: sanitizeDurationMs(fallbackStages.autofixMs),
      status: "passed",
    },
    {
      id: "stage-verify",
      roundNum: 0,
      kind: "verify",
      label: "verify",
      durationMs: sanitizeDurationMs(fallbackStages.verifyMs),
      status: "passed",
    },
  ];
  const stageFallback = allStages.filter((item) => item.durationMs > 0);
  return normalizePercentages(stageFallback);
}
