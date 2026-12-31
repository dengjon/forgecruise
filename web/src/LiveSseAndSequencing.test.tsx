import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App, scopeForEventType } from "./App";
import { SSE_EVENT_NAMES } from "./api/client";

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (err: unknown) => void;
}

function createDeferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (err: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

class ControllableEventSource {
  static instances: ControllableEventSource[] = [];

  url: string;
  closed = false;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((evt: MessageEvent) => void) | null = null;
  listeners = new Map<string, Set<EventListener>>();

  constructor(url: string) {
    this.url = url;
    ControllableEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: EventListener) {
    const set = this.listeners.get(type) ?? new Set();
    set.add(listener);
    this.listeners.set(type, set);
  }

  removeEventListener(type: string, listener: EventListener) {
    this.listeners.get(type)?.delete(listener);
  }

  emit(type: string, data?: unknown, lastEventId?: string) {
    const evt = new MessageEvent(type, {
      data: data === undefined ? "" : JSON.stringify(data),
      lastEventId: lastEventId ?? "",
    });
    for (const fn of this.listeners.get(type) ?? []) {
      fn(evt);
    }
  }

  close() {
    this.closed = true;
  }
}

function jsonResponse(payload: unknown): Response {
  return {
    ok: true,
    status: 200,
    json: async () => payload,
  } as Response;
}

const BASE_OVERVIEW = {
  project_name: "demo",
  default_branch: "main",
  protected_branches: ["main"],
  protected_paths: ["tests/"],
  runner: "mock",
  host: "local",
  max_concurrent_runs: 2,
  max_autofix_rounds: 3,
  counts_by_status: { active: 1 },
  needs_you_count: 0,
  active_runs_count: 1,
  active_lessons_count: 0,
  latest_event_id: 42,
  event_epoch: "ep-1",
  workspace_mode: "multi_project",
};

const BASE_HARNESS = {
  telemetry: {
    total_runs: 1,
    merged_runs: 0,
    active_runs: 1,
    needs_human_runs: 0,
    aborted_runs: 0,
    first_pass_review_rate: 0,
    avg_autofix_rounds: 0,
    human_intervention_rate: 0,
    findings_refuted_count: 0,
    false_positive_filter_rate: 0,
  },
  clusters: [],
  suggestions: [],
  lessons: [],
};

describe("Live SSE cursor/reset contract, request sequencing, and run detail isolation", () => {
  beforeEach(() => {
    ControllableEventSource.instances = [];
    window.localStorage.clear();
    window.history.replaceState(null, "", "/");
    vi.stubGlobal("EventSource", ControllableEventSource);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("refreshes during sustained traffic and reconnects an offline stream manually", async () => {
    vi.useFakeTimers();
    let lists = 0;
    vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/overview") return jsonResponse(BASE_OVERVIEW);
      if (path === "/api/specs") lists++;
      return jsonResponse(path === "/api/harness" ? BASE_HARNESS : []);
    });
    await act(async () => { render(<App />); });
    const stream = ControllableEventSource.instances[0];
    await act(async () => {
      for (let id = 43; id < 47; id++) {
        stream.emit("run.merged", { id, event_type: "run.merged" });
        vi.advanceTimersByTime(100);
      }
    });
    expect(lists).toBeGreaterThan(1);
    await act(async () => stream.onerror?.());
    await act(async () => {
      fireEvent.click(screen.getByLabelText("Refresh console data"));
    });
    expect(stream.closed).toBe(true);
    expect(ControllableEventSource.instances).toHaveLength(2);
  });

  it("waits for the overview cursor before requesting any list", async () => {
    const overview = createDeferred<Response>();
    const paths: string[] = [];
    vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      paths.push(path);
      if (path === "/api/overview") return overview.promise;
      return jsonResponse(path === "/api/harness" ? BASE_HARNESS : []);
    });
    render(<App />);
    expect(paths).toEqual(["/api/overview"]);
    await act(async () => overview.resolve(jsonResponse(BASE_OVERVIEW)));
    expect(paths.slice(1).sort()).toEqual([
      "/api/harness", "/api/projects", "/api/runs", "/api/specs",
    ]);
    expect(ControllableEventSource.instances[0].url).toContain("since_id=42");
  });

  it("clears previous project rows and preserves specs errors across lesson refreshes", async () => {
    vi.useFakeTimers();
    window.history.replaceState(null, "", "/?project=alpha");
    let failBeta = true;
    vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/overview") return jsonResponse(BASE_OVERVIEW);
      if (url.pathname === "/api/projects") {
        return jsonResponse([{ project_id: "alpha" }, { project_id: "beta" }]);
      }
      if (url.pathname === "/api/specs") {
        const project = url.searchParams.get("project");
        if (project === "beta" && failBeta) throw new Error("Beta specs unavailable");
        return jsonResponse([{
          id: "FIX-001", project_id: project, title: project + " only",
          kind: "fix", status: "active", target_branch: "main",
        }]);
      }
      return jsonResponse(url.pathname === "/api/harness" ? BASE_HARNESS : []);
    });
    await act(async () => { render(<App />); });
    expect(document.body.textContent).toContain("alpha only");
    await act(async () => {
      fireEvent.change(screen.getByLabelText("Filter by project"), {
        target: { value: "beta" },
      });
    });
    expect(document.body.textContent).not.toContain("alpha only");
    expect(screen.getByText("Beta specs unavailable")).toBeInTheDocument();
    const stream = ControllableEventSource.instances.at(-1)!;
    await act(async () => {
      stream.emit("lesson.updated", { id: 43, event_type: "lesson.updated" });
      vi.advanceTimersByTime(320);
    });
    expect(screen.getByText("Beta specs unavailable")).toBeInTheDocument();
    failBeta = false;
    await act(async () => {
      stream.emit("run.merged", { id: 44, event_type: "run.merged" });
      vi.advanceTimersByTime(320);
    });
    expect(document.body.textContent).toContain("beta only");
    expect(screen.queryByText("Beta specs unavailable")).toBeNull();
  });

  it("initializes SSE from overview watermark without reconnect loops, registers all backend events, and recovers cleanly on reset", async () => {
    vi.useFakeTimers();

    let latestEventId = 42;
    let eventEpoch = "ep-1";

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/projects") {
        return jsonResponse([
          {
            project_id: "alpha",
            project_name: "alpha",
            default_branch: "main",
            host: "github",
            runner: "codex",
            specs_count: 1,
            active_runs_count: 1,
            needs_you_count: 0,
          },
          {
            project_id: "beta",
            project_name: "beta",
            default_branch: "master",
            host: "github",
            runner: "codex",
            specs_count: 1,
            active_runs_count: 0,
            needs_you_count: 0,
          },
        ]);
      }
      if (url.pathname === "/api/overview") {
        return jsonResponse({
          ...BASE_OVERVIEW,
          latest_event_id: latestEventId,
          event_epoch: eventEpoch,
        });
      }
      if (url.pathname === "/api/specs") {
        const proj = url.searchParams.get("project");
        return jsonResponse(
          proj === "beta"
            ? [
                {
                  id: "BETA-1",
                  project_id: "beta",
                  title: "Beta spec",
                  kind: "feat",
                  status: "ready",
                  target_branch: "master",
                  owner: "bob",
                },
              ]
            : [
                {
                  id: "ALPHA-1",
                  project_id: "alpha",
                  title: "Alpha spec",
                  kind: "feat",
                  status: "active",
                  target_branch: "main",
                  owner: "alice",
                },
              ],
        );
      }
      if (url.pathname === "/api/runs") return jsonResponse([]);
      if (url.pathname === "/api/harness") return jsonResponse(BASE_HARNESS);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    // 1. Opened exactly ONCE with initial overview watermark since_id=42&epoch=ep-1
    expect(ControllableEventSource.instances).toHaveLength(1);
    const firstStream = ControllableEventSource.instances[0];
    expect(firstStream.url).toBe("/api/events?since_id=42&epoch=ep-1");

    // Registers ALL backend SSE event types including reset, handoff, skeptic, daemon, merge queue
    for (const evtName of [
      "reset",
      "handoff.updated",
      "run.handed_off",
      "run.boundary_approved",
      "run.coding_continuation",
      "review.skeptic_verified",
      "branch.provisioned",
      "daemon.error",
      "run.merge_queued",
      "run.merge_reverified",
      "scheduler.deferred",
    ]) {
      expect(SSE_EVENT_NAMES).toContain(evtName);
      expect(firstStream.listeners.get(evtName)?.size).toBe(1);
    }

    // 2. Subsequent overview refreshes with higher latest_event_id do NOT reconnect EventSource
    latestEventId = 48;
    act(() => {
      firstStream.emit("run.phase_changed", {
        id: 48,
        event_type: "run.phase_changed",
        run_id: "run-x",
      });
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(ControllableEventSource.instances).toHaveLength(1);
    expect(firstStream.closed).toBe(false);

    // 3. SSE `reset` triggers full snapshot reload and resumes EventSource from new watermark
    latestEventId = 99;
    eventEpoch = "ep-2";
    fetchMock.mockClear();

    await act(async () => {
      firstStream.emit("reset", {
        event_type: "reset",
        reason: "epoch_mismatch",
        event_epoch: "ep-2",
        latest_event_id: 99,
      });
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    const resetFetchUrls = fetchMock.mock.calls.map(([u]) => String(u)).sort();
    expect(resetFetchUrls).toEqual([
      "/api/harness",
      "/api/overview",
      "/api/projects",
      "/api/runs",
      "/api/specs?include_body=false",
    ]);
    expect(firstStream.closed).toBe(true);
    expect(ControllableEventSource.instances).toHaveLength(2);
    expect(ControllableEventSource.instances[1].url).toBe(
      "/api/events?since_id=99&epoch=ep-2",
    );

    // 4. Filter switch closes stream, resets discoveredOwners, and connects with new filter + watermark
    latestEventId = 105;
    const projectSelect = screen.getByLabelText("Filter by project");
    await act(async () => {
      fireEvent.change(projectSelect, { target: { value: "beta" } });
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(ControllableEventSource.instances[1].closed).toBe(true);
    expect(ControllableEventSource.instances).toHaveLength(3);
    expect(ControllableEventSource.instances[2].url).toBe(
      "/api/events?since_id=105&epoch=ep-2&project=beta",
    );
    const ownerSelect = screen.getByLabelText("Filter by owner");
    expect(ownerSelect.textContent).toContain("@bob");
    expect(ownerSelect.textContent).not.toContain("@alice");
  });

  it("drops out-of-order same-resource responses while preserving concurrent cross-resource responses", async () => {
    vi.useFakeTimers();

    const runsReq1 = createDeferred<Response>();
    const runsReq2 = createDeferred<Response>();
    const harnessReq1 = createDeferred<Response>();

    let runsCallCount = 0;
    let harnessCallCount = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/projects") return Promise.resolve(jsonResponse([]));
        if (url.pathname === "/api/overview") return Promise.resolve(jsonResponse(BASE_OVERVIEW));
        if (url.pathname === "/api/specs") return Promise.resolve(jsonResponse([]));
        if (url.pathname === "/api/runs") {
          runsCallCount += 1;
          if (runsCallCount === 1) return Promise.resolve(jsonResponse([]));
          if (runsCallCount === 2) return runsReq1.promise;
          return runsReq2.promise;
        }
        if (url.pathname === "/api/harness") {
          harnessCallCount += 1;
          if (harnessCallCount === 1) return Promise.resolve(jsonResponse(BASE_HARNESS));
          return harnessReq1.promise;
        }
        if (url.pathname.startsWith("/api/runs/")) {
          const id = decodeURIComponent(url.pathname.slice("/api/runs/".length));
          return Promise.resolve(
            jsonResponse({
              id,
              spec_id: "SPEC-1",
              phase: "coding",
              branch_name: "fc/spec-1",
              target_branch: "main",
              autofix_round: 0,
              max_autofix_rounds: 3,
              pr_approved: false,
              coding_ms: 0,
              review_ms: 0,
              autofix_ms: 0,
              verify_ms: 0,
              stage: "full",
              status_reason: "",
              steps: [],
              findings: [],
            }),
          );
        }
        return Promise.resolve(jsonResponse({}));
      }),
    );

    window.history.replaceState(null, "", "/?tab=harness");
    render(<App />);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    const stream = ControllableEventSource.instances[0];
    expect(stream).toBeDefined();

    // Trigger lesson.updated -> starts harnessReq1 (in flight)
    act(() => {
      stream.emit("lesson.updated", { id: 43, event_type: "lesson.updated" });
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
    });

    // While harnessReq1 is still in flight, trigger two sequential runs refreshes (runsReq1, then runsReq2)
    act(() => {
      stream.emit("run.phase_changed", { id: 44, event_type: "run.phase_changed" });
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
    });
    act(() => {
      stream.emit("run.phase_changed", { id: 45, event_type: "run.phase_changed" });
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
    });

    // Resolve newer runsReq2 first, then stale runsReq1, AND resolve concurrent harnessReq1
    await act(async () => {
      runsReq2.resolve(
        jsonResponse([
          {
            id: "run-fresh",
            spec_id: "SPEC-FRESH",
            phase: "merged",
            branch_name: "fc/fresh",
            target_branch: "main",
            autofix_round: 0,
            max_autofix_rounds: 3,
            pr_approved: true,
            coding_ms: 1000,
            review_ms: 0,
            autofix_ms: 0,
            verify_ms: 0,
            stage: "full",
            status_reason: "",
          },
        ]),
      );
      await Promise.resolve();
      await Promise.resolve();
    });

    await act(async () => {
      runsReq1.resolve(
        jsonResponse([
          {
            id: "run-stale",
            spec_id: "SPEC-STALE",
            phase: "coding",
            branch_name: "fc/stale",
            target_branch: "main",
            autofix_round: 0,
            max_autofix_rounds: 3,
            pr_approved: false,
            coding_ms: 1000,
            review_ms: 0,
            autofix_ms: 0,
            verify_ms: 0,
            stage: "full",
            status_reason: "",
          },
        ]),
      );
      harnessReq1.resolve(
        jsonResponse({
          ...BASE_HARNESS,
          lessons: [
            {
              id: "LES-CONCURRENT",
              title: "Concurrent harness response preserved",
              status: "active",
              cue: "Cue",
              guidance: "Guidance",
              counterexample: "",
            },
          ],
        }),
      );
      await Promise.resolve();
      await Promise.resolve();
    });

    // Cross-resource harnessReq1 WAS preserved despite concurrent runs refreshes
    expect(
      screen.getByText("Concurrent harness response preserved"),
    ).toBeInTheDocument();

    // Same-resource stale runsReq1 was dropped in favor of runsReq2
    fireEvent.click(screen.getByRole("button", { name: /Runs/i }));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getAllByText("run-fresh").length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText("run-stale")).not.toBeInTheDocument();
  });

  it("does not refetch active run detail when SSE updates an unrelated run, but refetches when active run updates", async () => {
    vi.useFakeTimers();

    const activeRun = {
      id: "run-active",
      project_id: "alpha",
      spec_id: "FEAT-1",
      phase: "coding",
      branch_name: "fc/feat-1",
      target_branch: "main",
      autofix_round: 0,
      max_autofix_rounds: 3,
      pr_approved: false,
      coding_ms: 1000,
      review_ms: 0,
      autofix_ms: 0,
      verify_ms: 0,
      stage: "full",
      status_reason: "",
      updated_at: "2026-12-24T01:00:00Z",
    };
    const otherRun = {
      ...activeRun,
      id: "run-other",
      spec_id: "FEAT-2",
    };

    const detailFetches: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/projects") return jsonResponse([]);
        if (url.pathname === "/api/overview") return jsonResponse(BASE_OVERVIEW);
        if (url.pathname === "/api/specs") return jsonResponse([]);
        if (url.pathname === "/api/runs") return jsonResponse([activeRun, otherRun]);
        if (url.pathname.startsWith("/api/runs/")) {
          detailFetches.push(url.pathname + url.search);
          return jsonResponse({ ...activeRun, steps: [], findings: [] });
        }
        if (url.pathname === "/api/harness") return jsonResponse(BASE_HARNESS);
        return jsonResponse({});
      }),
    );

    window.history.replaceState(null, "", "/?tab=runs&run=run-active");
    render(<App />);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(detailFetches).toEqual(["/api/runs/run-active?project=alpha"]);
    const stream = ControllableEventSource.instances[0];

    // Emit SSE update for unrelated run-other -> /api/runs refreshes, /api/runs/run-active does NOT refetch
    act(() => {
      stream.emit("run.phase_changed", {
        id: 43,
        event_type: "run.phase_changed",
        project_id: "alpha",
        run_id: "run-other",
      });
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(detailFetches).toHaveLength(1);

    // Emit SSE update for active run-active -> /api/runs/run-active DOES refetch
    act(() => {
      stream.emit("run.phase_changed", {
        id: 44,
        event_type: "run.phase_changed",
        project_id: "alpha",
        run_id: "run-active",
      });
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(detailFetches).toHaveLength(2);
  });

  it("refetches active run detail in single-repo mode when SSE carries project_id: null and summary fields are unchanged", async () => {
    vi.useFakeTimers();

    const singleRepoOverview = {
      ...BASE_OVERVIEW,
      workspace_mode: "single_repo",
    };

    const activeRun = {
      id: "run-single-1",
      project_id: null,
      spec_id: "FEAT-10",
      phase: "coding",
      branch_name: "fc/feat-10",
      target_branch: "main",
      autofix_round: 0,
      max_autofix_rounds: 3,
      pr_approved: false,
      coding_ms: 1000,
      review_ms: 0,
      autofix_ms: 0,
      verify_ms: 0,
      stage: "full",
      status_reason: "",
      updated_at: "2026-12-24T01:00:00Z",
    };
    const otherRun = {
      ...activeRun,
      id: "run-single-2",
      spec_id: "FEAT-11",
    };

    const detailFetches: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/projects") return jsonResponse([]);
        if (url.pathname === "/api/overview") return jsonResponse(singleRepoOverview);
        if (url.pathname === "/api/specs") return jsonResponse([]);
        if (url.pathname === "/api/runs") return jsonResponse([activeRun, otherRun]);
        if (url.pathname.startsWith("/api/runs/")) {
          detailFetches.push(url.pathname + url.search);
          return jsonResponse({ ...activeRun, steps: [], findings: [] });
        }
        if (url.pathname === "/api/harness") return jsonResponse(BASE_HARNESS);
        return jsonResponse({});
      }),
    );

    window.history.replaceState(null, "", "/?tab=runs&run=run-single-1");
    render(<App />);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(detailFetches).toEqual(["/api/runs/run-single-1"]);
    const stream = ControllableEventSource.instances[0];

    // Unrelated single-repo run event with project_id: null does NOT refetch active run detail
    act(() => {
      stream.emit("run.coding_continuation", {
        id: 43,
        event_type: "run.coding_continuation",
        project_id: null,
        run_id: "run-single-2",
      });
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(detailFetches).toHaveLength(1);

    // Active single-repo run event with project_id: null DOES refetch active run detail
    // even though activeRun summary fields remain unchanged
    act(() => {
      stream.emit("run.coding_continuation", {
        id: 44,
        event_type: "run.coding_continuation",
        project_id: null,
        run_id: "run-single-1",
      });
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(detailFetches).toEqual([
      "/api/runs/run-single-1",
      "/api/runs/run-single-1",
    ]);
  });

  it("subscribes to run.boundary_approved SSE and refreshes overview, specs, runs, and harness", async () => {
    vi.useFakeTimers();

    expect(SSE_EVENT_NAMES).toContain("run.boundary_approved");
    expect(scopeForEventType("run.boundary_approved")).toEqual({
      projects: true,
      overview: true,
      specs: true,
      runs: true,
      harness: true,
    });
    expect(scopeForEventType("run.phase_changed").harness).toBe(false);

    const fetchedPaths: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        fetchedPaths.push(url.pathname);
        if (url.pathname === "/api/overview") {
          return jsonResponse({
            ...BASE_OVERVIEW,
            allowed_paths_mode: "advisory",
            test_integrity_mode: "audit",
          });
        }
        if (url.pathname === "/api/harness") return jsonResponse(BASE_HARNESS);
        return jsonResponse([]);
      }),
    );

    render(<App />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    fetchedPaths.length = 0;
    const stream = ControllableEventSource.instances[0];
    expect(stream.listeners.get("run.boundary_approved")?.size).toBe(1);

    act(() => {
      stream.emit("run.boundary_approved", {
        id: 43,
        event_type: "run.boundary_approved",
        run_id: "run-99",
        spec_id: "FEAT-027",
      });
    });

    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(fetchedPaths.sort()).toEqual([
      "/api/harness",
      "/api/overview",
      "/api/projects",
      "/api/runs",
      "/api/specs",
    ]);
  });

  it("subscribes to run.held, run.unheld, and run.verify_profile_escalated and refreshes live console state without reconnect loops", async () => {
    vi.useFakeTimers();

    for (const evtName of [
      "run.held",
      "run.unheld",
      "run.verify_profile_escalated",
    ]) {
      expect(SSE_EVENT_NAMES).toContain(evtName);
      expect(scopeForEventType(evtName)).toEqual({
        projects: true,
        overview: true,
        specs: true,
        runs: true,
        harness: false,
      });
    }

    let currentSpec: Record<string, unknown> = {
      id: "FEAT-080",
      project_id: "alpha",
      title: "Live control SSE spec",
      kind: "feat",
      status: "ready",
      target_branch: "main",
      owner: "alice",
      held: false,
      hold_reason: null,
      held_by: null,
      forced_verify_profile: null,
    };

    const fetchedPaths: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        fetchedPaths.push(url.pathname);
        if (url.pathname === "/api/overview") return jsonResponse(BASE_OVERVIEW);
        if (url.pathname === "/api/specs") return jsonResponse([currentSpec]);
        if (url.pathname === "/api/harness") return jsonResponse(BASE_HARNESS);
        return jsonResponse([]);
      }),
    );

    render(<App />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(ControllableEventSource.instances).toHaveLength(1);
    const stream = ControllableEventSource.instances[0];
    expect(stream.listeners.get("run.held")?.size).toBe(1);
    expect(stream.listeners.get("run.unheld")?.size).toBe(1);
    expect(stream.listeners.get("run.verify_profile_escalated")?.size).toBe(1);

    // 1. run.held refreshes specs/overview/runs/projects and surfaces Held badge & unhold CLI
    fetchedPaths.length = 0;
    currentSpec = {
      ...currentSpec,
      held: true,
      hold_reason: "Freeze during rollout",
      held_by: "alice",
    };
    act(() => {
      stream.emit("run.held", {
        id: 43,
        event_type: "run.held",
        project_id: "alpha",
        spec_id: "FEAT-080",
      });
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(fetchedPaths.sort()).toEqual([
      "/api/overview",
      "/api/projects",
      "/api/runs",
      "/api/specs",
    ]);
    expect(screen.getByText("Freeze during rollout")).toBeInTheDocument();
    expect(
      screen.getByText("forgecruise run unhold FEAT-080 --project alpha"),
    ).toBeInTheDocument();
    expect(ControllableEventSource.instances).toHaveLength(1);
    expect(stream.closed).toBe(false);

    // 2. run.verify_profile_escalated refreshes without recreating EventSource
    fetchedPaths.length = 0;
    currentSpec = {
      ...currentSpec,
      forced_verify_profile: "full-suite",
    };
    act(() => {
      stream.emit("run.verify_profile_escalated", {
        id: 44,
        event_type: "run.verify_profile_escalated",
        project_id: "alpha",
        spec_id: "FEAT-080",
      });
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(fetchedPaths.sort()).toEqual([
      "/api/overview",
      "/api/projects",
      "/api/runs",
      "/api/specs",
    ]);
    expect(
      screen.getByText("Verify Profile Escalated · full-suite"),
    ).toBeInTheDocument();
    expect(ControllableEventSource.instances).toHaveLength(1);
    expect(stream.closed).toBe(false);

    // 3. run.unheld clears Held callout while keeping forced_verify_profile and zero reconnects
    fetchedPaths.length = 0;
    currentSpec = {
      ...currentSpec,
      held: false,
      hold_reason: null,
      held_by: null,
    };
    act(() => {
      stream.emit("run.unheld", {
        id: 45,
        event_type: "run.unheld",
        project_id: "alpha",
        spec_id: "FEAT-080",
      });
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(fetchedPaths.sort()).toEqual([
      "/api/overview",
      "/api/projects",
      "/api/runs",
      "/api/specs",
    ]);
    expect(screen.queryByText("Freeze during rollout")).not.toBeInTheDocument();
    expect(
      screen.getByText("Verify Profile Escalated · full-suite"),
    ).toBeInTheDocument();
    expect(ControllableEventSource.instances).toHaveLength(1);
    expect(stream.closed).toBe(false);
  });

  it("coalesces high-frequency research.trial_recorded bursts, refreshes on research.audited and research.decided, handles reset, and retains FEAT-081 control subscriptions", async () => {
    vi.useFakeTimers();

    // Verify all research + FEAT-081 control SSE subscriptions remain registered
    for (const evtName of [
      "research.trial_recorded",
      "research.audited",
      "research.decided",
      "run.held",
      "run.unheld",
      "run.verify_profile_escalated",
      "run.boundary_approved",
    ]) {
      expect(SSE_EVENT_NAMES).toContain(evtName);
    }

    expect(scopeForEventType("research.trial_recorded")).toEqual({
      projects: false,
      overview: false,
      specs: true,
      runs: true,
      harness: false,
    });
    expect(scopeForEventType("research.audited")).toEqual({
      projects: true,
      overview: true,
      specs: true,
      runs: true,
      harness: true,
    });
    expect(scopeForEventType("research.decided")).toEqual({
      projects: true,
      overview: true,
      specs: true,
      runs: true,
      harness: true,
    });

    const researchRun = {
      id: "run-res-1",
      project_id: "alpha",
      spec_id: "SPIKE-088",
      phase: "researching",
      branch_name: "fc/research-SPIKE-088",
      target_branch: "main",
      autofix_round: 0,
      max_autofix_rounds: 0,
      pr_approved: false,
      coding_ms: 0,
      review_ms: 0,
      autofix_ms: 0,
      verify_ms: 0,
      stage: "full",
      status_reason: "",
      updated_at: "2026-12-31T01:00:00Z",
    };

    const fetchedPaths: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        fetchedPaths.push(url.pathname);
        if (url.pathname === "/api/overview") return jsonResponse(BASE_OVERVIEW);
        if (url.pathname === "/api/runs") return jsonResponse([researchRun]);
        if (url.pathname === "/api/runs/run-res-1") {
          return jsonResponse({ ...researchRun, steps: [], findings: [] });
        }
        if (url.pathname === "/api/specs/SPIKE-088/research") {
          return jsonResponse({
            project_id: "alpha",
            spec_id: "SPIKE-088",
            title: "Research burst spec",
            run_id: "run-res-1",
            attempt_id: "att-run-res-1-e1",
            epoch: 1,
            backend: "sandbox-local",
            substate: "executing",
            active_revision: 0,
            base_oid: "a".repeat(40),
            policy_sha: "b".repeat(64),
            created_at: "2026-12-31T01:00:00Z",
            updated_at: "2026-12-31T01:00:00Z",
            trials: [],
            decision_history: [],
            report_excerpt: "",
          });
        }
        if (url.pathname === "/api/harness") return jsonResponse(BASE_HARNESS);
        return jsonResponse([]);
      }),
    );

    window.history.replaceState(null, "", "/?tab=runs&run=run-res-1");
    render(<App />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(ControllableEventSource.instances).toHaveLength(1);
    const stream = ControllableEventSource.instances[0];
    expect(stream.listeners.get("research.trial_recorded")?.size).toBe(1);
    expect(stream.listeners.get("research.audited")?.size).toBe(1);
    expect(stream.listeners.get("research.decided")?.size).toBe(1);

    // 1. Burst of 15 rapid research.trial_recorded events coalesces into ONE scoped refresh
    fetchedPaths.length = 0;
    act(() => {
      for (let i = 1; i <= 15; i += 1) {
        stream.emit("research.trial_recorded", {
          id: 100 + i,
          event_type: "research.trial_recorded",
          project_id: "alpha",
          spec_id: "SPIKE-088",
          run_id: "run-res-1",
        });
      }
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(fetchedPaths.filter((p) => p === "/api/specs")).toHaveLength(1);
    expect(fetchedPaths.filter((p) => p === "/api/runs")).toHaveLength(1);
    expect(fetchedPaths.filter((p) => p === "/api/runs/run-res-1")).toHaveLength(1);
    expect(
      fetchedPaths.filter((p) => p === "/api/specs/SPIKE-088/research"),
    ).toHaveLength(1);
    expect(fetchedPaths).not.toContain("/api/harness");
    expect(ControllableEventSource.instances).toHaveLength(1);
    expect(stream.closed).toBe(false);

    // 2. research.audited triggers full refresh including /api/harness without reconnect
    fetchedPaths.length = 0;
    act(() => {
      stream.emit("research.audited", {
        id: 200,
        event_type: "research.audited",
        project_id: "alpha",
        spec_id: "SPIKE-088",
        run_id: "run-res-1",
      });
    });
    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(fetchedPaths).toContain("/api/overview");
    expect(fetchedPaths).toContain("/api/harness");
    expect(fetchedPaths).toContain("/api/specs");
    expect(fetchedPaths).toContain("/api/runs");
    expect(ControllableEventSource.instances).toHaveLength(1);

    // 3. Explicit SSE reset reseeds stream cleanly
    act(() => {
      stream.emit("reset", {
        event_type: "reset",
        reason: "slow_client_overflow",
        event_epoch: "epoch-new",
        latest_event_id: 250,
      });
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(ControllableEventSource.instances).toHaveLength(2);
    expect(stream.closed).toBe(true);
  });
});
