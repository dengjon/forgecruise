import { useEffect, useRef, useState } from "react";
import type { components } from "./schema";

export type OverviewResponse = components["schemas"]["OverviewResponse"];
export type ProjectSummary = components["schemas"]["ProjectSummary"];
export type HandoffEnvelope = components["schemas"]["HandoffEnvelope"];
export type SpecView = components["schemas"]["SpecView"];
export type RunRecord = components["schemas"]["RunRecord"];
export type RunDetail = components["schemas"]["RunDetail"];
export type FileDiffStat = components["schemas"]["FileDiffStat"];
export type RiskAuditItem = components["schemas"]["RiskAuditItem"];
export type EvidenceBrief = components["schemas"]["EvidenceBrief"];
export type ArchitectureModuleNode = components["schemas"]["ArchitectureModuleNode"];
export type ArchitectureEdge = components["schemas"]["ArchitectureEdge"];
export type ArchitectureLayerSummary = components["schemas"]["ArchitectureLayerSummary"];
export type ArchitectureSnapshot = components["schemas"]["ArchitectureSnapshot"];
export type SymbolChange = components["schemas"]["SymbolChange"];
export type DependencyEdgeChange = components["schemas"]["DependencyEdgeChange"];
export type BlastRadiusSummary = components["schemas"]["BlastRadiusSummary"];
export type StructuralDiff = components["schemas"]["StructuralDiff"];
export type TimelineStep = components["schemas"]["TimelineStep"];
export type ReviewFinding = components["schemas"]["ReviewFinding"];
export type HarnessSnapshot = components["schemas"]["HarnessSnapshot"];
export type TelemetryReport = components["schemas"]["TelemetryReport"];
export type FailureCluster = components["schemas"]["FailureCluster"];
export type Suggestion = components["schemas"]["Suggestion"];
export type Lesson = components["schemas"]["Lesson"];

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

async function getJson<T>(path: string): Promise<T> {
  const response = await fetch(path, {
    method: "GET",
    headers: { Accept: "application/json" },
  });
  if (!response.ok) {
    throw new Error(`GET ${path} failed with HTTP ${response.status}`);
  }
  return (await response.json()) as T;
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
  getArchitecture: (filters?: Pick<ScopeFilters, "project">) =>
    getJson<ArchitectureSnapshot>(
      withQuery("/api/architecture", {
        project: filters?.project,
      }),
    ),
};

export type SseConnectionState = "connecting" | "live" | "offline";

const SSE_EVENT_NAMES = [
  "spec.created",
  "spec.updated",
  "spec.approved",
  "spec.review_required",
  "spec.retried",
  "run.started",
  "run.phase_changed",
  "run.merge_queued",
  "run.merge_reverified",
  "run.needs_human",
  "run.merged",
  "run.aborted",
  "run.recovered",
  "scheduler.deferred",
  "pr.approved",
  "lesson.updated",
  "handoff.updated",
] as const;

export function useLiveEvents(
  onEvent: (eventType: string) => void,
  filters?: ScopeFilters,
): SseConnectionState {
  const [state, setState] = useState<SseConnectionState>("connecting");
  const callbackRef = useRef(onEvent);
  callbackRef.current = onEvent;

  const project = filters?.project?.trim() || "";
  const owner = filters?.owner?.trim() || "";

  useEffect(() => {
    if (typeof EventSource === "undefined") {
      setState("offline");
      return;
    }

    const eventsUrl = withQuery("/api/events", {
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

    const emit = (eventType: string) => {
      setState("live");
      callbackRef.current(eventType);
    };

    source.onmessage = (evt) => {
      let resolvedType = "message";
      if (typeof evt.data === "string" && evt.data.trim()) {
        try {
          const parsed = JSON.parse(evt.data) as { event_type?: unknown };
          if (typeof parsed.event_type === "string" && parsed.event_type.trim()) {
            resolvedType = parsed.event_type.trim();
          }
        } catch {
          // Non-JSON payload; fall back to generic message scope
        }
      }
      emit(resolvedType);
    };

    const listeners: Array<[string, EventListener]> = [];
    for (const evtName of SSE_EVENT_NAMES) {
      const listener: EventListener = () => emit(evtName);
      source.addEventListener(evtName, listener);
      listeners.push([evtName, listener]);
    }

    return () => {
      for (const [evtName, listener] of listeners) {
        source.removeEventListener(evtName, listener);
      }
      source.close();
    };
  }, [project, owner]);

  return state;
}
