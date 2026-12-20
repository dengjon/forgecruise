import type { components } from "./schema";

// The daemon serializes all model fields, including defaults and nulls.
type Complete<T> = T extends object ? { [K in keyof T]-?: Complete<T[K]> } : T;
type Schema = Complete<components["schemas"]>;
export type Actor = Schema["Actor"] & { project_id: string };
export type Project = Schema["Project"];
export type Plan = Schema["Plan"];
export type Draft = Schema["PlanDraft"];
export type Revision = Schema["PlanRevision"];
export type Comment = Schema["ReviewComment"];
export type Budget = Schema["BudgetLimits"];
export type Run = Schema["Run"];
export type Task = Schema["TaskNode"];
export type Issue = Schema["ExceptionRecord"];
export type Evidence = Schema["EvidenceItem"];
export type Decision = Schema["AcceptanceDecision"];
export type Bundle = Omit<Schema["EvidenceBundle"], "prior_returns"> & {
  prior_returns: Decision[];
};
export type BundleInfo = {
  bundle: Bundle;
  merge_tier: string;
  decisions: Decision[];
  merge_intent: Schema["MergeIntent"] | null;
  remote_snapshot: Schema["VCSSnapshot"] | null;
};
export type RunInfo = {
  progress: { next_action: string; age_seconds: number; stalled: boolean };
  run: Run;
  task_graph: Schema["TaskGraph"] | null;
  attempts: (Schema["Attempt"] & { worktree_path?: string })[];
};
export type Logs = {
  events: {
    seq: number;
    type: string;
    at: string;
    data: unknown;
    actor: string;
    cause: string;
  }[];
  attempts: unknown[];
};
export const limits = {
  max_repair_rounds: "修复轮数",
  max_infra_retries: "设施重试",
  max_attempt_wall_ms: "单次时长 (ms)",
  max_total_wall_ms: "总时长 (ms)",
  max_tokens: "Token",
  max_concurrent_slots: "并发槽位",
  max_cost_amount: "金额上限",
  unit_price_per_1k_tokens: "千 Token 单价",
  cost_currency: "币种",
};
