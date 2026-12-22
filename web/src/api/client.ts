import { useEffect, useRef, useState } from "react";
import type { components } from "./schema";

export type OverviewResponse = components["schemas"]["OverviewResponse"];
export type ProjectSummary = components["schemas"]["ProjectSummary"];
export type HandoffEnvelope = components["schemas"]["HandoffEnvelope"];
export type SpecView = components["schemas"]["SpecView"];
export type RunRecord = components["schemas"]["RunRecord"];
export type RunDetail = components["schemas"]["RunDetail"];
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

function withQuery(basePath: string, params: Record<string, string | undefined>): string {
  const qs = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value && value.trim()) {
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
  listSpecs: (filters?: ScopeFilters & { targetBranch?: string }) =>
    getJson<SpecView[]>(
      withQuery("/api/specs", {
        project: filters?.project,
        owner: filters?.owner,
        target_branch: filters?.targetBranch,
      }),
    ),
  getSpec: (specId: string, project?: string) =>
    getJson<SpecView>(
      withQuery(`/api/specs/${encodeURIComponent(specId)}`, {
        project,
      }),
    ),
  listRuns: (filters?: ScopeFilters & { specId?: string }) =>
    getJson<RunRecord[]>(
      withQuery("/api/runs", {
        project: filters?.project,
        owner: filters?.owner,
        spec_id: filters?.specId,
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

export function useLiveEvents(
  onEvent: () => void,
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
    const eventNames = [
      "spec.created",
      "spec.updated",
      "spec.approved",
      "spec.review_required",
      "spec.retried",
      "run.started",
      "run.phase_changed",
      "run.needs_human",
      "run.merged",
      "run.aborted",
      "run.recovered",
      "pr.approved",
      "lesson.updated",
      "handoff.updated",
    ];

    source.onopen = () => {
      setState("live");
    };

    source.onerror = () => {
      setState("offline");
    };

    const handleTrigger = () => {
      setState("live");
      callbackRef.current();
    };

    source.onmessage = handleTrigger;
    for (const evtName of eventNames) {
      source.addEventListener(evtName, handleTrigger);
    }

    return () => {
      source.close();
    };
  }, [project, owner]);

  return state;
}
