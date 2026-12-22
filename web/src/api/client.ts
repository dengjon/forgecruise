import { useEffect, useRef, useState } from "react";
import type { components } from "./schema";

export type OverviewResponse = components["schemas"]["OverviewResponse"];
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
  getOverview: () => getJson<OverviewResponse>("/api/overview"),
  listSpecs: (filters?: { owner?: string; targetBranch?: string }) => {
    const params = new URLSearchParams();
    if (filters?.owner) params.set("owner", filters.owner);
    if (filters?.targetBranch) params.set("target_branch", filters.targetBranch);
    const qs = params.toString();
    return getJson<SpecView[]>(qs ? `/api/specs?${qs}` : "/api/specs");
  },
  getSpec: (specId: string) => getJson<SpecView>(`/api/specs/${encodeURIComponent(specId)}`),
  listRuns: () => getJson<RunRecord[]>("/api/runs"),
  getRun: (runId: string) => getJson<RunDetail>(`/api/runs/${encodeURIComponent(runId)}`),
  getHarness: () => getJson<HarnessSnapshot>("/api/harness"),
};

export type SseConnectionState = "connecting" | "live" | "offline";

export function useLiveEvents(onEvent: () => void): SseConnectionState {
  const [state, setState] = useState<SseConnectionState>("connecting");
  const callbackRef = useRef(onEvent);
  callbackRef.current = onEvent;

  useEffect(() => {
    if (typeof EventSource === "undefined") {
      setState("offline");
      return;
    }

    const source = new EventSource("/api/events");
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
  }, []);

  return state;
}
