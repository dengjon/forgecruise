import type { ReviewFinding, TimelineStep } from "../api/client";
import { computeElapsedMs } from "./format";

export type FindingDelta =
  | "fixed"
  | "recurred"
  | "escalated"
  | "new"
  | "open"
  | "filtered";

export interface AnnotatedFinding {
  finding: ReviewFinding;
  delta: FindingDelta;
  isFiltered: boolean;
  previousSeverity?: ReviewFinding["severity"] | null;
  matchedOriginId?: string | null;
}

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
  findings: AnnotatedFinding[];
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
  "refuted_by_poc",
]);

const SEVERITY_RANK: Record<string, number> = {
  nit: 0,
  minor: 1,
  major: 2,
  blocker: 3,
};

const TITLE_STOP_WORDS = new Set<string>([
  "the",
  "and",
  "for",
  "with",
  "from",
  "that",
  "this",
  "into",
  "onto",
  "are",
  "was",
  "were",
  "has",
  "have",
  "had",
  "can",
  "may",
  "its",
  "our",
  "via",
  "use",
]);

export function isMicroStep(step: Pick<TimelineStep, "kind">): boolean {
  return MICRO_STEP_KINDS.has(step.kind);
}

export function isFilteredDisposition(
  disposition: string | null | undefined,
): boolean {
  if (!disposition) return false;
  return FILTERED_DISPOSITIONS.has(disposition);
}

export function isUnresolvedOrRecurred(item: AnnotatedFinding): boolean {
  if (item.isFiltered) return false;
  return (
    item.delta === "open" ||
    item.delta === "new" ||
    item.delta === "recurred" ||
    item.delta === "escalated"
  );
}

export function severityRank(severity: string | null | undefined): number {
  if (!severity) return 0;
  return SEVERITY_RANK[severity.toLowerCase()] ?? 0;
}

export function effectiveStepDurationMs(
  step: Pick<TimelineStep, "duration_ms" | "status" | "started_at">,
  nowMs?: number,
): number {
  const recorded = Math.max(0, step.duration_ms ?? 0);
  if (step.status === "running") {
    const elapsed = computeElapsedMs(step.started_at, nowMs);
    if (elapsed != null) {
      return Math.max(recorded, elapsed);
    }
  }
  return recorded;
}

function normalizePath(filePath: string | null | undefined): string {
  if (!filePath) return "";
  return filePath
    .trim()
    .replaceAll("\\", "/")
    .replace(/^\.\//, "")
    .replace(/^\/+/, "")
    .toLowerCase();
}

function normalizeCategory(category: string | null | undefined): string {
  return (category ?? "").trim().toLowerCase();
}

function normalizeTitle(title: string | null | undefined): string {
  return (title ?? "").trim().toLowerCase().replace(/\s+/g, " ");
}

function tokenizeTitle(title: string | null | undefined): Set<string> {
  const raw = (title ?? "").toLowerCase();
  const tokens = raw.split(/[^a-z0-9_]+/);
  const result = new Set<string>();
  for (const token of tokens) {
    if (token.length >= 3 && !TITLE_STOP_WORDS.has(token)) {
      result.add(token);
    }
  }
  return result;
}

function computeFallbackSimilarity(
  earlier: ReviewFinding,
  later: ReviewFinding,
): number {
  const catA = normalizeCategory(earlier.category);
  const catB = normalizeCategory(later.category);
  if (catA !== catB) return 0;

  const pathA = normalizePath(earlier.file_path);
  const pathB = normalizePath(later.file_path);
  const bothHavePath = Boolean(pathA && pathB);
  const samePath = pathA === pathB;

  if (bothHavePath && !samePath) {
    return 0;
  }

  const titleA = normalizeTitle(earlier.title);
  const titleB = normalizeTitle(later.title);
  if (titleA && titleA === titleB) {
    return samePath ? 0.95 : 0.75;
  }

  const tokensA = tokenizeTitle(earlier.title);
  const tokensB = tokenizeTitle(later.title);
  let intersection = 0;
  for (const tok of tokensA) {
    if (tokensB.has(tok)) intersection += 1;
  }
  const minSize = Math.min(tokensA.size, tokensB.size);
  const unionSize = tokensA.size + tokensB.size - intersection;
  const overlapMin = minSize > 0 ? intersection / minSize : 0;
  const jaccard = unionSize > 0 ? intersection / unionSize : 0;

  if (samePath && bothHavePath) {
    if (intersection >= 2 || overlapMin >= 0.4 || jaccard >= 0.3) {
      return 0.5 + 0.4 * Math.max(overlapMin, jaccard);
    }
    if (
      earlier.line != null &&
      later.line != null &&
      Math.abs(earlier.line - later.line) <= 15 &&
      intersection >= 1
    ) {
      return 0.55;
    }
    return 0;
  }

  // When one or both findings lack file_path, require stronger title overlap.
  if (intersection >= 2 && jaccard >= 0.5) {
    return 0.45 + 0.3 * jaccard;
  }
  return 0;
}

function matchesOriginId(
  earlier: ReviewFinding,
  later: ReviewFinding,
): boolean {
  const laterOrigin = later.origin_finding_id?.trim();
  if (!laterOrigin) return false;
  if (laterOrigin === earlier.id) return true;
  const earlierOrigin = earlier.origin_finding_id?.trim();
  return Boolean(earlierOrigin && earlierOrigin === laterOrigin);
}

/**
 * Annotate review findings across completed review rounds with convergence deltas:
 * - `filtered`: non-active advisory disposition (downgraded/refuted)
 * - `fixed`: absent as an active finding in a subsequent completed review round
 * - `escalated`: matched across rounds at higher severity
 * - `recurred`: matched across rounds at equal or lower severity
 * - `new`: first introduced in a round > 0 without a prior match
 * - `open`: active finding in the latest review round with no subsequent round yet
 */
export function annotateFindingsConvergence(
  findings: ReviewFinding[],
  steps: TimelineStep[] = [],
): AnnotatedFinding[] {
  if (findings.length === 0) return [];

  const completedReviewRoundSet = new Set<number>();
  for (const step of steps) {
    if (step.kind === "review" && step.status !== "running") {
      completedReviewRoundSet.add(step.round_num ?? 0);
    }
  }
  for (const finding of findings) {
    completedReviewRoundSet.add(finding.round_num ?? 0);
  }
  const completedReviewRounds = Array.from(completedReviewRoundSet).sort(
    (a, b) => a - b,
  );

  // Partition active findings by round in ascending order
  const activeByRound = new Map<number, ReviewFinding[]>();
  for (const finding of findings) {
    if (isFilteredDisposition(finding.disposition)) continue;
    const round = finding.round_num ?? 0;
    const list = activeByRound.get(round) ?? [];
    list.push(finding);
    activeByRound.set(round, list);
  }

  // Track backward matches (later.id -> earlier finding) and forward matches (earlier.id -> later finding)
  const prevMatchById = new Map<string, ReviewFinding>();
  const nextMatchById = new Map<string, ReviewFinding>();

  const activeRounds = Array.from(activeByRound.keys()).sort((a, b) => a - b);

  // Match consecutive and earlier active findings into each round > first
  for (let i = 1; i < activeRounds.length; i += 1) {
    const currRound = activeRounds[i];
    const currFindings = activeByRound.get(currRound) ?? [];
    const usedPrevIds = new Set<string>();

    // Candidate earlier rounds ordered most recent first
    const earlierRounds = activeRounds.slice(0, i).reverse();

    // Pass 1: exact origin_finding_id matching
    for (const curr of currFindings) {
      let matched: ReviewFinding | null = null;
      for (const prevRound of earlierRounds) {
        const prevList = activeByRound.get(prevRound) ?? [];
        const hit = prevList.find((prev) => matchesOriginId(prev, curr));
        if (hit) {
          matched = hit;
          break;
        }
      }
      if (matched) {
        prevMatchById.set(curr.id, matched);
        usedPrevIds.add(matched.id);
        if (!nextMatchById.has(matched.id)) {
          nextMatchById.set(matched.id, curr);
        }
      }
    }

    // Pass 2: fallback (file_path, category) + title token overlap matching
    interface CandidatePair {
      curr: ReviewFinding;
      prev: ReviewFinding;
      score: number;
      roundDistance: number;
    }

    const candidates: CandidatePair[] = [];
    for (const curr of currFindings) {
      if (prevMatchById.has(curr.id)) continue;
      for (let rIdx = 0; rIdx < earlierRounds.length; rIdx += 1) {
        const prevRound = earlierRounds[rIdx];
        const prevList = activeByRound.get(prevRound) ?? [];
        for (const prev of prevList) {
          if (usedPrevIds.has(prev.id)) continue;
          const score = computeFallbackSimilarity(prev, curr);
          if (score > 0) {
            candidates.push({ curr, prev, score, roundDistance: rIdx });
          }
        }
      }
    }

    // Prefer higher similarity, then closer previous round
    candidates.sort((a, b) => {
      if (b.score !== a.score) return b.score - a.score;
      return a.roundDistance - b.roundDistance;
    });

    for (const pair of candidates) {
      if (prevMatchById.has(pair.curr.id) || usedPrevIds.has(pair.prev.id)) {
        continue;
      }
      prevMatchById.set(pair.curr.id, pair.prev);
      usedPrevIds.add(pair.prev.id);
      if (!nextMatchById.has(pair.prev.id)) {
        nextMatchById.set(pair.prev.id, pair.curr);
      }
    }
  }

  return findings.map((finding) => {
    const filtered = isFilteredDisposition(finding.disposition);
    if (filtered) {
      return {
        finding,
        delta: "filtered" as const,
        isFiltered: true,
        previousSeverity: null,
        matchedOriginId: finding.origin_finding_id ?? null,
      };
    }

    const roundNum = finding.round_num ?? 0;
    const prevMatch = prevMatchById.get(finding.id) ?? null;
    const nextMatch = nextMatchById.get(finding.id) ?? null;
    const hasSubsequentCompletedReview = completedReviewRounds.some(
      (r) => r > roundNum,
    );

    let delta: FindingDelta;
    let previousSeverity: ReviewFinding["severity"] | null = null;

    if (hasSubsequentCompletedReview) {
      if (!nextMatch) {
        delta = "fixed";
        if (prevMatch) {
          previousSeverity = prevMatch.severity;
        }
      } else if (severityRank(nextMatch.severity) > severityRank(finding.severity)) {
        delta = "escalated";
        if (prevMatch) {
          previousSeverity = prevMatch.severity;
        }
      } else if (
        prevMatch &&
        severityRank(finding.severity) > severityRank(prevMatch.severity)
      ) {
        delta = "escalated";
        previousSeverity = prevMatch.severity;
      } else {
        delta = "recurred";
        if (prevMatch) {
          previousSeverity = prevMatch.severity;
        }
      }
    } else if (prevMatch) {
      previousSeverity = prevMatch.severity;
      delta =
        severityRank(finding.severity) > severityRank(prevMatch.severity)
          ? "escalated"
          : "recurred";
    } else if (roundNum > 0) {
      delta = "new";
    } else {
      delta = "open";
    }

    return {
      finding,
      delta,
      isFiltered: false,
      previousSeverity,
      matchedOriginId:
        finding.origin_finding_id ?? prevMatch?.origin_finding_id ?? prevMatch?.id ?? null,
    };
  });
}

function deriveRoundStatus(
  steps: TimelineStep[],
  findings: AnnotatedFinding[],
): TimelineStep["status"] {
  if (steps.some((step) => step.status === "running")) return "running";
  if (steps.some((step) => step.status === "failed")) return "failed";
  if (steps.some((step) => step.status === "passed")) return "passed";
  if (steps.length > 0) return steps[steps.length - 1].status;

  const hasActiveBlocking = findings.some(
    (item) =>
      !item.isFiltered &&
      (item.finding.severity === "blocker" || item.finding.severity === "major"),
  );
  return hasActiveBlocking ? "failed" : "passed";
}

/**
 * Group TimelineStep[] and ReviewFinding[] by `round_num`, separating primary
 * execution steps from verification micro-steps (`path_check`, `pr_sync`), while
 * preserving chronological order of multiple `coding`/`autofix` attempts inside
 * the same round.
 */
export function groupTimelineByRound(
  steps: TimelineStep[],
  findings: ReviewFinding[],
  nowMs?: number,
): RoundGroup[] {
  const annotated = annotateFindingsConvergence(findings, steps);

  const stepsByRound = new Map<number, TimelineStep[]>();
  const findingsByRound = new Map<number, AnnotatedFinding[]>();
  const roundNumbers = new Set<number>();

  for (const step of steps) {
    const round = step.round_num ?? 0;
    roundNumbers.add(round);
    const list = stepsByRound.get(round) ?? [];
    list.push(step);
    stepsByRound.set(round, list);
  }

  for (const item of annotated) {
    const round = item.finding.round_num ?? 0;
    roundNumbers.add(round);
    const list = findingsByRound.get(round) ?? [];
    list.push(item);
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

    for (const item of roundFindings) {
      if (item.isFiltered) {
        severityCounts.filtered += 1;
      } else if (item.finding.severity === "blocker") {
        severityCounts.blocker += 1;
      } else if (item.finding.severity === "major") {
        severityCounts.major += 1;
      } else if (item.finding.severity === "minor") {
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

/**
 * Build horizontal stage latency waterfall segments across rounds from primary steps,
 * falling back to aggregate stage totals when step-level timings are unavailable.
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
    const total = Math.max(
      rawSegments.reduce((sum, seg) => sum + Math.max(seg.durationMs, 1), 0),
      1,
    );
    return rawSegments.map((seg) => ({
      ...seg,
      percent: (Math.max(seg.durationMs, 1) / total) * 100,
    }));
  }

  const allStages: Array<{
    id: string;
    kind: TimelineStep["kind"];
    label: string;
    durationMs: number;
  }> = [
    { id: "stage-coding", kind: "coding", label: "coding", durationMs: fallbackStages.codingMs },
    { id: "stage-review", kind: "review", label: "review", durationMs: fallbackStages.reviewMs },
    { id: "stage-autofix", kind: "autofix", label: "autofix", durationMs: fallbackStages.autofixMs },
    { id: "stage-verify", kind: "verify", label: "verify", durationMs: fallbackStages.verifyMs },
  ];
  const stageFallback = allStages.filter((item) => item.durationMs > 0);

  if (stageFallback.length === 0) return [];

  const total = Math.max(
    stageFallback.reduce((sum, item) => sum + item.durationMs, 0),
    1,
  );
  return stageFallback.map((item) => ({
    id: item.id,
    roundNum: 0,
    kind: item.kind,
    label: item.label,
    durationMs: item.durationMs,
    percent: (item.durationMs / total) * 100,
    status: "passed",
  }));
}
