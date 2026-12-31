import { useEffect, useRef, useState } from "react";
import type { components } from "./schema";

export type OverviewResponse = components["schemas"]["OverviewResponse"];
export type ProjectSummary = components["schemas"]["ProjectSummary"];
export type HandoffEnvelope = components["schemas"]["HandoffEnvelope"];
export type SpecView = components["schemas"]["SpecView"];
export type BoundaryPauseSummary = components["schemas"]["BoundaryPauseSummary"];
export type BoundaryApprovalGrant = components["schemas"]["BoundaryApprovalGrant"];
export type BoundaryNonWaivableReason = components["schemas"]["BoundaryNonWaivableReason"];
export type PathBoundaryCheck = components["schemas"]["PathBoundaryCheck"];
export type DiffBudgetStats = components["schemas"]["DiffBudgetStats"];
export type RunRecord = components["schemas"]["RunRecord"];
export type RunDetail = components["schemas"]["RunDetail"];
export type TimelineStep = components["schemas"]["TimelineStep"];
export type ReviewFinding = components["schemas"]["ReviewFinding"];
export type HarnessSnapshot = components["schemas"]["HarnessSnapshot"];
export type TelemetryReport = components["schemas"]["TelemetryReport"];
export type ClusterEvidence = components["schemas"]["ClusterEvidence"];
export type FailureCluster = components["schemas"]["FailureCluster"];
export type Suggestion = components["schemas"]["Suggestion"];
export type Lesson = components["schemas"]["Lesson"];
export type ResearchDecisionSummary = components["schemas"]["ResearchDecisionSummary"];
export type ResearchDetailResponse = components["schemas"]["ResearchDetailResponse"];
export type ResearchContractSummary = components["schemas"]["ResearchContractSummary"];
export type ResearchTrialSummary = components["schemas"]["ResearchTrialSummary"];
export type ResearchReplaySummary = components["schemas"]["ResearchReplaySummary"];
export type ResearchAuditSummary = components["schemas"]["ResearchAuditSummary"];
export type ResearchBudgetDimensionSummary =
  components["schemas"]["ResearchBudgetDimensionSummary"];
export type ResearchBudgetLedgerSummary =
  components["schemas"]["ResearchBudgetLedgerSummary"];
export type ResearchDecisionRecord = components["schemas"]["ResearchDecisionRecord"];
export type ResearchPortfolioSummary = components["schemas"]["ResearchPortfolioSummary"];

export interface ScopeFilters {
  project?: string;
  owner?: string;
}

export interface ListSpecsFilters extends ScopeFilters {
  targetBranch?: string;
  includeBody?: boolean;
  includeArchived?: boolean;
}

export interface ListRunsFilters extends ScopeFilters {
  specId?: string;
  phase?: string;
  limit?: number;
}

export interface FetchSpecResearchOptions {
  project?: string;
  runId?: string;
  attemptId?: string;
  signal?: AbortSignal;
}

export interface LiveSseEvent {
  eventType: string;
  projectId: string | null;
  runId: string | null;
  specId: string | null;
  cursor: string | null;
  eventId: number | null;
  eventEpoch: string | null;
  latestEventId: number | null;
  reason: string | null;
}

export interface LiveEventsOptions extends ScopeFilters {
  enabled?: boolean;
  sinceId?: number | null;
  eventEpoch?: string | null;
  streamGeneration?: number;
}

type QueryValue = string | number | boolean | undefined;

function withQuery(basePath: string, params: Record<string, QueryValue>): string {
  const qs = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (typeof value === "boolean") {
      qs.set(key, value ? "true" : "false");
    } else if (typeof value === "number" && Number.isFinite(value)) {
      qs.set(key, String(value));
    } else if (typeof value === "string" && value.trim()) {
      qs.set(key, value.trim());
    }
  }
  const encoded = qs.toString();
  return encoded ? `${basePath}?${encoded}` : basePath;
}

async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(path, {
    method: "GET",
    headers: { Accept: "application/json" },
    ...(signal ? { signal } : {}),
  });
  if (!response.ok) {
    const err = new Error(
      `GET ${path} failed with HTTP ${response.status}`,
    ) as Error & { status?: number };
    err.status = response.status;
    throw err;
  }
  return (await response.json()) as T;
}

export function fetchSpecResearch(
  specId: string,
  opts?: FetchSpecResearchOptions,
): Promise<ResearchDetailResponse> {
  return getJson<ResearchDetailResponse>(
    withQuery(`/api/specs/${encodeURIComponent(specId)}/research`, {
      project: opts?.project,
      run_id: opts?.runId,
      attempt_id: opts?.attemptId,
    }),
    opts?.signal,
  );
}

export const apiClient = {
  listProjects: () => getJson<ProjectSummary[]>("/api/projects"),
  getOverview: (filters?: ScopeFilters) =>
    getJson<OverviewResponse>(
      withQuery("/api/overview", {
        project: filters?.project,
        owner: filters?.owner,
      }),
    ),
  listSpecs: (filters?: ListSpecsFilters) =>
    getJson<SpecView[]>(
      withQuery("/api/specs", {
        project: filters?.project,
        owner: filters?.owner,
        target_branch: filters?.targetBranch,
        include_body: filters?.includeBody,
        include_archived: filters?.includeArchived,
      }),
    ),
  getSpec: (specId: string, project?: string) =>
    getJson<SpecView>(
      withQuery(`/api/specs/${encodeURIComponent(specId)}`, {
        project,
      }),
    ),
  getSpecResearch: fetchSpecResearch,
  listRuns: (filters?: ListRunsFilters) =>
    getJson<RunRecord[]>(
      withQuery("/api/runs", {
        project: filters?.project,
        owner: filters?.owner,
        spec_id: filters?.specId,
        phase: filters?.phase,
        limit: filters?.limit,
      }),
    ),
  getRun: (runId: string, project?: string) =>
    getJson<RunDetail>(
      withQuery(`/api/runs/${encodeURIComponent(runId)}`, {
        project,
      }),
    ),
  getHarness: (filters?: ScopeFilters) =>
    getJson<HarnessSnapshot>(
      withQuery("/api/harness", {
        project: filters?.project,
        owner: filters?.owner,
      }),
    ),
};

export type SseConnectionState = "connecting" | "live" | "offline";

export const SSE_EVENT_NAMES = [
  "reset",
  "spec.created",
  "spec.updated",
  "spec.approved",
  "spec.review_required",
  "spec.retried",
  "spec.converted",
  "run.started",
  "run.phase_changed",
  "run.coding_continuation",
  "run.handed_off",
  "run.merge_queued",
  "run.merge_reverified",
  "run.merge_blocked",
  "run.needs_human",
  "run.boundary_approved",
  "run.held",
  "run.unheld",
  "run.verify_profile_escalated",
  "run.merged",
  "run.aborted",
  "run.recovered",
  "review.skeptic_verified",
  "branch.provisioned",
  "scheduler.deferred",
  "daemon.error",
  "host.warning",
  "archive.pending_compensation",
  "pr.approved",
  "lesson.updated",
  "handoff.updated",
  "research.trial_recorded",
  "research.audited",
  "research.decided",
] as const;

function parseSseMessage(fallbackType: string, evt: Event): LiveSseEvent {
  const msg = evt as MessageEvent;
  const rawData = typeof msg.data === "string" ? msg.data.trim() : "";
  const lastEventId =
    typeof msg.lastEventId === "string" && msg.lastEventId.trim()
      ? msg.lastEventId.trim()
      : null;

  let resolvedType = fallbackType;
  let projectId: string | null = null;
  let runId: string | null = null;
  let specId: string | null = null;
  let eventId: number | null = null;
  let eventEpoch: string | null = null;
  let latestEventId: number | null = null;
  let reason: string | null = null;

  if (rawData) {
    try {
      const parsed = JSON.parse(rawData) as Record<string, unknown>;
      if (typeof parsed.event_type === "string" && parsed.event_type.trim()) {
        resolvedType = parsed.event_type.trim();
      }
      if (typeof parsed.project_id === "string" && parsed.project_id.trim()) {
        projectId = parsed.project_id.trim();
      }
      if (typeof parsed.run_id === "string" && parsed.run_id.trim()) {
        runId = parsed.run_id.trim();
      }
      if (typeof parsed.spec_id === "string" && parsed.spec_id.trim()) {
        specId = parsed.spec_id.trim();
      }
      if (typeof parsed.id === "number" && Number.isFinite(parsed.id)) {
        eventId = parsed.id;
      }
      if (typeof parsed.event_epoch === "string" && parsed.event_epoch.trim()) {
        eventEpoch = parsed.event_epoch.trim();
      }
      if (
        typeof parsed.latest_event_id === "number" &&
        Number.isFinite(parsed.latest_event_id)
      ) {
        latestEventId = parsed.latest_event_id;
      }
      if (typeof parsed.reason === "string" && parsed.reason.trim()) {
        reason = parsed.reason.trim();
      }
    } catch {
      // Non-JSON payload; fall back to named event type
    }
  }

  let cursor = lastEventId;
  if (!cursor) {
    const seq = eventId ?? latestEventId;
    if (seq != null) {
      cursor = eventEpoch ? `${eventEpoch}:${seq}` : String(seq);
    }
  }

  return {
    eventType: resolvedType,
    projectId,
    runId,
    specId,
    cursor,
    eventId,
    eventEpoch,
    latestEventId,
    reason,
  };
}

export function useLiveEvents(
  onEvent: (event: LiveSseEvent) => void,
  options?: LiveEventsOptions,
): SseConnectionState {
  const [state, setState] = useState<SseConnectionState>("connecting");
  const callbackRef = useRef(onEvent);
  callbackRef.current = onEvent;

  const enabled = options?.enabled ?? true;
  const project = options?.project?.trim() || "";
  const owner = options?.owner?.trim() || "";
  const sinceId =
    typeof options?.sinceId === "number" &&
    Number.isFinite(options.sinceId) &&
    options.sinceId >= 0
      ? Math.floor(options.sinceId)
      : undefined;
  const eventEpoch = options?.eventEpoch?.trim() || "";
  const streamGeneration = options?.streamGeneration ?? 0;

  useEffect(() => {
    if (typeof EventSource === "undefined") {
      setState("offline");
      return;
    }

    if (!enabled) {
      setState("connecting");
      return;
    }

    setState("connecting");

    const eventsUrl = withQuery("/api/events", {
      since_id: sinceId,
      epoch: eventEpoch || undefined,
      project: project || undefined,
      owner: owner || undefined,
    });
    const source = new EventSource(eventsUrl);

    source.onopen = () => {
      setState("live");
    };

    source.onerror = () => {
      setState("offline");
    };

    const emit = (fallbackType: string, evt: Event) => {
      setState("live");
      callbackRef.current(parseSseMessage(fallbackType, evt));
    };

    source.onmessage = (evt) => {
      emit("message", evt);
    };

    const listeners: Array<[string, EventListener]> = [];
    for (const evtName of SSE_EVENT_NAMES) {
      const listener: EventListener = (evt) => emit(evtName, evt);
      source.addEventListener(evtName, listener);
      listeners.push([evtName, listener]);
    }

    return () => {
      for (const [evtName, listener] of listeners) {
        source.removeEventListener(evtName, listener);
      }
      source.close();
    };
  }, [enabled, project, owner, sinceId, eventEpoch, streamGeneration]);

  return state;
}
