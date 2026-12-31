import type { RunRecord, SpecView } from "../api/client";
import type { SpecPartition } from "./urlState";

export type PipelineFunnelKey =
  | "needs_you"
  | "active"
  | "runnable"
  | "blocked"
  | "pending_promotion";

export type SpecGroupBy = "status" | "branch" | "owner" | "flat";

const TRANSIENT_RUN_PHASES = new Set<string>([
  "coding",
  "in_review",
  "auto_fixing",
  "verifying",
  "merging",
  "researching",
]);

export function isLiveRun(run: RunRecord): boolean {
  if (!TRANSIENT_RUN_PHASES.has(run.phase)) return false;
  if (run.stage === "dispatch" && Boolean(run.finished_at)) return false;
  return true;
}

export function isLiveSpec(spec: SpecView): boolean {
  if (typeof spec.is_live === "boolean") {
    return spec.is_live;
  }
  return spec.status === "active";
}

export function isPendingPromotion(spec: SpecView): boolean {
  return spec.status === "merged" && spec.landed_on_default_branch === false;
}

export function isDraftSpec(spec: SpecView): boolean {
  return spec.status === "draft";
}

export function isArchiveSpec(spec: SpecView): boolean {
  if (spec.status === "closed") return true;
  if (spec.status === "merged") {
    return spec.landed_on_default_branch !== false;
  }
  return false;
}

export function isActivePipelineSpec(spec: SpecView): boolean {
  return !isDraftSpec(spec) && !isArchiveSpec(spec);
}

export function isNeedsYouSpec(spec: SpecView): boolean {
  if (typeof spec.needs_you === "boolean") {
    return spec.needs_you;
  }
  return (
    spec.active_gate != null ||
    spec.status === "needs_human" ||
    spec.status === "review_required"
  );
}

export function isRunnableReady(spec: SpecView): boolean {
  return (
    spec.status === "ready" && (spec.unmet_dependencies?.length ?? 0) === 0
  );
}

export function isBlockedReady(spec: SpecView): boolean {
  return spec.status === "ready" && (spec.unmet_dependencies?.length ?? 0) > 0;
}

export function getSpecPartition(spec: SpecView): SpecPartition {
  if (isDraftSpec(spec)) return "draft";
  if (isArchiveSpec(spec)) return "archive";
  return "active";
}

export function classifyActiveBucket(spec: SpecView): PipelineFunnelKey {
  if (isNeedsYouSpec(spec)) return "needs_you";
  if (isLiveSpec(spec)) return "active";
  if (isRunnableReady(spec)) return "runnable";
  if (isBlockedReady(spec)) return "blocked";
  if (isPendingPromotion(spec)) return "pending_promotion";
  return "runnable";
}

export function matchesFunnelFilter(
  spec: SpecView,
  funnelFilter: string,
): boolean {
  if (!funnelFilter || funnelFilter === "all") return true;
  switch (funnelFilter) {
    case "needs_you":
      return isNeedsYouSpec(spec);
    case "active":
      return isLiveSpec(spec);
    case "runnable":
      return isRunnableReady(spec);
    case "blocked":
      return isBlockedReady(spec);
    case "pending_promotion":
      return isPendingPromotion(spec);
    default:
      return spec.status === funnelFilter;
  }
}

export function specKey(spec: Pick<SpecView, "id" | "project_id">): string {
  return `${spec.project_id ?? "default"}:${spec.id}`;
}
