import {
  Activity,
  FolderGit2,
  GitBranch,
  Layers,
  Moon,
  PlayCircle,
  RefreshCw,
  Sun,
  User,
} from "lucide-react";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  apiClient,
  useLiveEvents,
  type HarnessSnapshot,
  type LiveSseEvent,
  type OverviewResponse,
  type ProjectSummary,
  type RunRecord,
  type SpecView,
} from "./api/client";
import { SpecDrawer } from "./components/SpecDrawer";
import { isActivePipelineSpec } from "./utils/specPartitions";
import {
  readUrlState,
  writeUrlState,
  type ConsoleTab,
  type SpecPartition,
  type SpecsViewMode,
} from "./utils/urlState";
import { HarnessView } from "./views/HarnessView";
import { RunsView } from "./views/RunsView";
import { SpecsView } from "./views/SpecsView";

type ThemeMode = "light" | "dark";
type ResourceKey = "projects" | "overview" | "specs" | "runs" | "harness";

const OWNER_STORAGE_KEY = "fc-owner-handle";
const OWNER_ALL = "__all__";
const OWNER_MINE = "__mine__";
const SSE_DEBOUNCE_MS = 300;

interface SpecSelection {
  id: string;
  projectId?: string | null;
}

interface RunSelection {
  id: string;
  projectId?: string | null;
}

interface RefreshScope {
  projects: boolean;
  overview: boolean;
  specs: boolean;
  runs: boolean;
  harness: boolean;
}

interface SseWatermark {
  scopeKey: string;
  sinceId: number;
  eventEpoch: string | null;
  generation: number;
}

const EMPTY_REFRESH_SCOPE: RefreshScope = {
  projects: false,
  overview: false,
  specs: false,
  runs: false,
  harness: false,
};

const TERMINAL_RUN_EVENTS = new Set<string>([
  "run.merged",
  "run.aborted",
  "run.needs_human",
  "run.boundary_approved",
  "run.recovered",
  "run.handed_off",
]);

const CONTROL_RUN_EVENTS = new Set<string>([
  "run.held",
  "run.unheld",
  "run.verify_profile_escalated",
]);

function readInitialTheme(): ThemeMode {
  if (typeof window === "undefined") return "light";
  const saved = window.localStorage?.getItem("fc-theme");
  if (saved === "dark" || saved === "light") return saved;
  return "light";
}

function readSavedMyOwner(): string {
  if (typeof window === "undefined") return "";
  try {
    return window.localStorage?.getItem(OWNER_STORAGE_KEY)?.trim() ?? "";
  } catch {
    return "";
  }
}

function resolveInitialOwnerMode(rawOwner: string): string {
  if (!rawOwner) return OWNER_ALL;
  const savedMine = readSavedMyOwner();
  if (
    rawOwner.toLowerCase() === "me" ||
    (savedMine && rawOwner.toLowerCase() === savedMine.toLowerCase())
  ) {
    return OWNER_MINE;
  }
  return rawOwner;
}

export function scopeForEventType(eventType: string): RefreshScope {
  const normalized = eventType.trim().toLowerCase();
  if (normalized === "research.trial_recorded") {
    return {
      projects: false,
      overview: false,
      specs: true,
      runs: true,
      harness: false,
    };
  }
  if (normalized === "research.audited" || normalized === "research.decided") {
    return {
      projects: true,
      overview: true,
      specs: true,
      runs: true,
      harness: true,
    };
  }
  if (TERMINAL_RUN_EVENTS.has(normalized)) {
    return {
      projects: true,
      overview: true,
      specs: true,
      runs: true,
      harness: true,
    };
  }
  if (CONTROL_RUN_EVENTS.has(normalized)) {
    return {
      projects: true,
      overview: true,
      specs: true,
      runs: true,
      harness: false,
    };
  }
  if (normalized.startsWith("run.")) {
    return {
      projects: false,
      overview: true,
      specs: true,
      runs: true,
      harness: false,
    };
  }
  if (normalized === "lesson.updated" || normalized.startsWith("lesson.")) {
    return {
      projects: false,
      overview: true,
      specs: false,
      runs: false,
      harness: true,
    };
  }
  if (normalized.startsWith("spec.")) {
    return {
      projects: true,
      overview: true,
      specs: true,
      runs: normalized === "spec.converted",
      harness: false,
    };
  }
  if (
    normalized.startsWith("pr.") ||
    normalized.startsWith("handoff.") ||
    normalized.startsWith("branch.") ||
    normalized.startsWith("review.") ||
    normalized.startsWith("scheduler.")
  ) {
    return {
      projects: false,
      overview: true,
      specs: true,
      runs: true,
      harness: false,
    };
  }
  return {
    projects: true,
    overview: true,
    specs: true,
    runs: true,
    harness: true,
  };
}

function BrandMark() {
  return (
    <svg
      width="26"
      height="26"
      viewBox="0 0 28 28"
      fill="none"
      aria-hidden="true"
      className="shrink-0"
    >
      <rect
        x="1"
        y="1"
        width="26"
        height="26"
        rx="7"
        fill="var(--fc-accent-bg)"
        stroke="var(--fc-accent-border)"
        strokeWidth="1.25"
      />
      <path
        d="M 8.5 9.5 H 19.5 M 8.5 14 H 15.5 M 8.5 18.5 V 9.5"
        stroke="var(--fc-accent)"
        strokeWidth="2.1"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <circle cx="19.5" cy="18.5" r="2.3" fill="var(--fc-emerald)" />
    </svg>
  );
}

export function App() {
  const initialUrl = useMemo(() => readUrlState(), []);

  const [tab, setTab] = useState<ConsoleTab>(initialUrl.tab);
  const [theme, setTheme] = useState<ThemeMode>(readInitialTheme);
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [selectedProject, setSelectedProject] = useState<string>(initialUrl.project);
  const [ownerMode, setOwnerMode] = useState<string>(() =>
    resolveInitialOwnerMode(initialUrl.owner),
  );
  const [myOwnerHandle, setMyOwnerHandle] = useState<string>(readSavedMyOwner);
  const [discoveredOwners, setDiscoveredOwners] = useState<string[]>([]);

  // Specs workbench URL-synced state
  const [partition, setPartition] = useState<SpecPartition>(initialUrl.partition);
  const [viewMode, setViewMode] = useState<SpecsViewMode>(initialUrl.view);
  const [statusFilter, setStatusFilter] = useState<string>(initialUrl.status);
  const [branchFilter, setBranchFilter] = useState<string>(initialUrl.branch);
  const [kindFilter, setKindFilter] = useState<string>(initialUrl.kind);
  const [searchQuery, setSearchQuery] = useState<string>(initialUrl.q);

  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [specs, setSpecs] = useState<SpecView[]>([]);
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [harness, setHarness] = useState<HarnessSnapshot | null>(null);
  const [sseWatermark, setSseWatermark] = useState<SseWatermark | null>(null);
  const [runEventRevisions, setRunEventRevisions] = useState<
    Record<string, number>
  >({});
  const [researchEventRevisions, setResearchEventRevisions] = useState<
    Record<string, number>
  >({});
  const [resetRevision, setResetRevision] = useState(0);
  const [drawerSpec, setDrawerSpec] = useState<SpecSelection | null>(() =>
    initialUrl.spec
      ? { id: initialUrl.spec, projectId: initialUrl.project || null }
      : null,
  );
  const [selectedRun, setSelectedRun] = useState<RunSelection | null>(() =>
    initialUrl.run
      ? { id: initialUrl.run, projectId: initialUrl.project || null }
      : null,
  );
  const [errors, setErrors] = useState<Partial<Record<ResourceKey, string>>>({});
  const error = Object.values(errors)[0];

  const effectiveOwner = useMemo(() => {
    if (ownerMode === OWNER_ALL) return "";
    if (ownerMode === OWNER_MINE) return myOwnerHandle.trim();
    return ownerMode.trim();
  }, [ownerMode, myOwnerHandle]);

  const activeFilters = useMemo(
    () => ({
      project: selectedProject || undefined,
      owner: effectiveOwner || undefined,
    }),
    [selectedProject, effectiveOwner],
  );

  const scopeKey = `${selectedProject}\0${effectiveOwner}`;

  const isMultiProject =
    projects.length > 1 || overview?.workspace_mode === "multi_project";
  const showProjectBadges = isMultiProject && !selectedProject;

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    try {
      window.localStorage?.setItem("fc-theme", theme);
    } catch {
      // Ignore storage errors in restricted environments
    }
  }, [theme]);

  useEffect(() => {
    try {
      if (myOwnerHandle.trim()) {
        window.localStorage?.setItem(OWNER_STORAGE_KEY, myOwnerHandle.trim());
      } else {
        window.localStorage?.removeItem(OWNER_STORAGE_KEY);
      }
    } catch {
      // Ignore storage errors in restricted environments
    }
  }, [myOwnerHandle]);

  // Synchronize console navigation & filter state bidirectionally with URL query parameters
  useEffect(() => {
    writeUrlState({
      tab,
      project: selectedProject,
      owner: effectiveOwner,
      partition,
      view: partition === "active" ? viewMode : "table",
      status: statusFilter,
      branch: branchFilter,
      kind: kindFilter,
      q: searchQuery,
      spec: drawerSpec?.id ?? "",
      run: selectedRun?.id ?? "",
    });
  }, [
    tab,
    selectedProject,
    effectiveOwner,
    partition,
    viewMode,
    statusFilter,
    branchFilter,
    kindFilter,
    searchQuery,
    drawerSpec,
    selectedRun,
  ]);

  // Filter-generation epoch + per-resource request sequence numbers prevent
  // cross-resource cancellation while dropping out-of-order same-resource or
  // stale-filter responses.
  const filterEpochRef = useRef(0);
  const resourceSeqRef = useRef<Record<ResourceKey, number>>({
    projects: 0,
    overview: 0,
    specs: 0,
    runs: 0,
    harness: 0,
  });

  const pendingScopeRef = useRef<RefreshScope>({ ...EMPTY_REFRESH_SCOPE });
  const pendingRunKeysRef = useRef<Set<string>>(new Set());
  const pendingResearchKeysRef = useRef<Set<string>>(new Set());
  const debounceTimerRef = useRef<number | null>(null);
  const prevProjectRef = useRef<string>(selectedProject);
  const ownersByProjectRef = useRef<Map<string, string[]>>(new Map());

  const clearPendingDebounce = useCallback(() => {
    if (debounceTimerRef.current !== null) {
      window.clearTimeout(debounceTimerRef.current);
      debounceTimerRef.current = null;
    }
    pendingScopeRef.current = { ...EMPTY_REFRESH_SCOPE };
    pendingRunKeysRef.current.clear();
    pendingResearchKeysRef.current.clear();
  }, []);

  const updateDiscoveredOwners = useCallback(
    (loadedSpecs: SpecView[], projectKey: string, isOwnerFiltered: boolean) => {
      const extracted = new Set<string>();
      for (const item of loadedSpecs) {
        if (item.owner && item.owner.trim()) {
          extracted.add(item.owner.trim());
        }
      }
      if (!isOwnerFiltered) {
        const sorted = Array.from(extracted).sort((a, b) => a.localeCompare(b));
        ownersByProjectRef.current.set(projectKey, sorted);
        setDiscoveredOwners(sorted);
        return;
      }
      setDiscoveredOwners((prev) => {
        const merged = new Set(prev);
        for (const owner of extracted) {
          merged.add(owner);
        }
        const sorted = Array.from(merged).sort((a, b) => a.localeCompare(b));
        if (sorted.length > 0) {
          ownersByProjectRef.current.set(projectKey, sorted);
        }
        return sorted;
      });
    },
    [],
  );

  const fetchResource = useCallback(
    async <T,>(
      key: ResourceKey,
      filterEpoch: number,
      fetcher: () => Promise<T>,
      onApply: (data: T) => void,
    ): Promise<void> => {
      const seq = ++resourceSeqRef.current[key];
      const isCurrent = () =>
        filterEpoch === filterEpochRef.current &&
        seq === resourceSeqRef.current[key];
      try {
        const data = await fetcher();
        if (!isCurrent()) return;
        onApply(data);
        setErrors((prev) => {
          if (!(key in prev)) return prev;
          const next = { ...prev };
          delete next[key];
          return next;
        });
      } catch (reason) {
        if (!isCurrent()) return;
        setErrors((prev) => ({
          ...prev,
          [key]: reason instanceof Error ? reason.message : "Failed to load console data",
        }));
      }
    },
    [],
  );

  const refreshScoped = useCallback(
    async (scope: RefreshScope) => {
      const fEpoch = filterEpochRef.current;
      const tasks: Array<Promise<unknown>> = [];

      if (scope.projects) {
        tasks.push(
          fetchResource(
            "projects",
            fEpoch,
            () => apiClient.listProjects(),
            (projList) => {
              setProjects(Array.isArray(projList) ? projList : []);
            },
          ),
        );
      }
      if (scope.overview) {
        tasks.push(
          fetchResource(
            "overview",
            fEpoch,
            () => apiClient.getOverview(activeFilters),
            (ov) => {
              setOverview(ov);
            },
          ),
        );
      }
      if (scope.specs) {
        tasks.push(
          fetchResource(
            "specs",
            fEpoch,
            () => apiClient.listSpecs({ ...activeFilters, includeBody: false }),
            (sp) => {
              setSpecs(sp);
              updateDiscoveredOwners(
                sp,
                selectedProject,
                Boolean(effectiveOwner),
              );
            },
          ),
        );
      }
      if (scope.runs) {
        tasks.push(
          fetchResource(
            "runs",
            fEpoch,
            () => apiClient.listRuns(activeFilters),
            (rn) => {
              setRuns(rn);
            },
          ),
        );
      }
      if (scope.harness) {
        tasks.push(
          fetchResource(
            "harness",
            fEpoch,
            () => apiClient.getHarness(activeFilters),
            (hs) => {
              setHarness(hs);
            },
          ),
        );
      }

      await Promise.all(tasks);
    },
    [
      activeFilters,
      effectiveOwner,
      fetchResource,
      selectedProject,
      updateDiscoveredOwners,
    ],
  );

  const refreshAll = useCallback(
    async (options?: { reseedStream?: boolean }) => {
      const fEpoch = filterEpochRef.current;
      const reseedStream = Boolean(options?.reseedStream);
      // Capture the replay cursor before any list can read an older snapshot.
      await fetchResource(
        "overview",
        fEpoch,
        () => apiClient.getOverview(activeFilters),
        (ov) => {
          setOverview(ov);
          setSseWatermark((prev) => {
            if (!reseedStream && prev && prev.scopeKey === scopeKey) {
              return prev;
            }
            return {
              scopeKey: scopeKey,
              sinceId: Math.max(0, ov.latest_event_id ?? 0),
              eventEpoch: ov.event_epoch ?? null,
              generation: (prev?.generation ?? 0) + 1,
            };
          });
        },
      );
      if (fEpoch !== filterEpochRef.current) return;
      await refreshScoped({
        overview: false,
        projects: true,
        specs: true,
        runs: true,
        harness: true,
      });
    },
    [activeFilters, fetchResource, refreshScoped, scopeKey],
  );

  useLayoutEffect(() => {
    filterEpochRef.current += 1;
    setErrors({});
    clearPendingDebounce();

    if (prevProjectRef.current !== selectedProject) {
      prevProjectRef.current = selectedProject;
      setSpecs([]);
      setRuns([]);
      setOverview(null);
      setHarness(null);
      setDiscoveredOwners(
        ownersByProjectRef.current.get(selectedProject) ?? [],
      );
    }

    void refreshAll({ reseedStream: true });

    return () => {
      filterEpochRef.current += 1;
      clearPendingDebounce();
    };
  }, [clearPendingDebounce, refreshAll, selectedProject]);

  const handleSseEvent = useCallback(
    (event: LiveSseEvent) => {
      const normalized = event.eventType.trim().toLowerCase();
      if (normalized === "reset") {
        clearPendingDebounce();
        setResetRevision((rev) => rev + 1);
        void refreshAll({ reseedStream: true });
        return;
      }

      const eventProjectKey = event.projectId ?? (selectedProject || null) ?? "default";
      if (event.runId) {
        pendingRunKeysRef.current.add(`${eventProjectKey}:${event.runId}`);
      }
      if (normalized.startsWith("research.") && event.specId) {
        pendingResearchKeysRef.current.add(`${eventProjectKey}:${event.specId}`);
      }

      const next = scopeForEventType(event.eventType);
      const pending = pendingScopeRef.current;
      pending.projects = pending.projects || next.projects;
      pending.overview = pending.overview || next.overview;
      pending.specs = pending.specs || next.specs;
      pending.runs = pending.runs || next.runs;
      pending.harness = pending.harness || next.harness;

      if (debounceTimerRef.current !== null) return;
      debounceTimerRef.current = window.setTimeout(() => {
        const toRun = { ...pendingScopeRef.current };
        const flushedRunKeys = Array.from(pendingRunKeysRef.current);
        const flushedResearchKeys = Array.from(pendingResearchKeysRef.current);
        pendingScopeRef.current = { ...EMPTY_REFRESH_SCOPE };
        pendingRunKeysRef.current.clear();
        pendingResearchKeysRef.current.clear();
        debounceTimerRef.current = null;

        if (flushedRunKeys.length > 0) {
          setRunEventRevisions((prev) => {
            const updated = { ...prev };
            for (const key of flushedRunKeys) {
              updated[key] = (updated[key] ?? 0) + 1;
            }
            return updated;
          });
        }
        if (flushedResearchKeys.length > 0) {
          setResearchEventRevisions((prev) => {
            const updated = { ...prev };
            for (const key of flushedResearchKeys) {
              updated[key] = (updated[key] ?? 0) + 1;
            }
            return updated;
          });
        }
        void refreshScoped(toRun);
      }, SSE_DEBOUNCE_MS);
    },
    [clearPendingDebounce, refreshAll, refreshScoped, selectedProject],
  );

  const activeWatermark =
    sseWatermark && sseWatermark.scopeKey === scopeKey ? sseWatermark : null;

  const sseState = useLiveEvents(handleSseEvent, {
    ...activeFilters,
    enabled: activeWatermark !== null,
    sinceId: activeWatermark?.sinceId ?? null,
    eventEpoch: activeWatermark?.eventEpoch ?? null,
    streamGeneration: activeWatermark?.generation ?? 0,
  });

  const activeSpec = useMemo(() => {
    if (!drawerSpec) return null;
    if (drawerSpec.projectId) {
      return (
        specs.find(
          (item) =>
            item.id === drawerSpec.id &&
            item.project_id === drawerSpec.projectId,
        ) ?? null
      );
    }
    const unscoped = specs.find(
      (item) => item.id === drawerSpec.id && !item.project_id,
    );
    if (unscoped) return unscoped;
    const matches = specs.filter((item) => item.id === drawerSpec.id);
    return matches.length === 1 ? matches[0] : null;
  }, [specs, drawerSpec]);

  const activePipelineCount = useMemo(
    () => specs.filter(isActivePipelineSpec).length,
    [specs],
  );

  const unresolvedSuggestionsCount = useMemo(
    () => (harness?.suggestions ?? []).filter((s) => !s.resolved).length,
    [harness],
  );

  const handlePartitionChange = (next: SpecPartition) => {
    setPartition(next);
    if (next !== "active" && viewMode !== "table") {
      setViewMode("table");
    }
    if (next !== "active" && statusFilter) {
      setStatusFilter("");
    }
  };

  const handleSelectSpec = (specId: string, projectId?: string | null) => {
    setDrawerSpec({
      id: specId,
      projectId: projectId ?? (selectedProject || null),
    });
  };

  const handleOpenRun = (runId: string, projectId?: string | null) => {
    setDrawerSpec(null);
    setSelectedRun({
      id: runId,
      projectId: projectId ?? (selectedProject || null),
    });
    setTab("runs");
  };

  const handleOwnerFilterChange = useCallback(
    (nextOwner: string) => {
      setSelectedRun(null);
      const trimmed = nextOwner.trim();
      if (!trimmed) {
        setOwnerMode(OWNER_ALL);
        return;
      }
      const savedMine = myOwnerHandle.trim();
      if (savedMine && trimmed.toLowerCase() === savedMine.toLowerCase()) {
        setOwnerMode(OWNER_MINE);
        return;
      }
      setOwnerMode(trimmed);
    },
    [myOwnerHandle],
  );

  const toggleTheme = () => {
    setTheme((prev) => (prev === "light" ? "dark" : "light"));
  };

  const ownerOptions = useMemo(() => {
    const all = new Set(discoveredOwners);
    if (
      ownerMode !== OWNER_ALL &&
      ownerMode !== OWNER_MINE &&
      ownerMode.trim()
    ) {
      all.add(ownerMode.trim());
    }
    return Array.from(all).sort((a, b) => a.localeCompare(b));
  }, [discoveredOwners, ownerMode]);

  const activeRunsCount = overview?.active_runs_count ?? 0;
  const needsYouCount = overview?.needs_you_count ?? 0;
  const defaultMaxAutofixRounds = overview?.max_autofix_rounds ?? null;

  return (
    <div className="min-h-screen text-[var(--fc-text)]">
      {/* Top Precision Command Header */}
      <header className="fc-header sticky top-0 z-30">
        <div className="mx-auto flex max-w-[1440px] flex-wrap items-center justify-between gap-3 px-5 py-2.5">
          {/* Project Identity & Multi-Project / Owner Scope Switchers */}
          <div className="flex flex-wrap items-center gap-2.5">
            <BrandMark />
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-sm font-semibold tracking-tight">
                ForgeCruise
              </span>

              {isMultiProject ? (
                <label className="fc-panel flex items-center gap-1.5 px-2 py-1 text-xs">
                  <FolderGit2 className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
                  <select
                    aria-label="Filter by project"
                    value={selectedProject}
                    onChange={(e) => {
                      setSelectedProject(e.target.value);
                      setDrawerSpec(null);
                      setSelectedRun(null);
                    }}
                    className="fc-mono cursor-pointer border-0 bg-transparent pr-1 text-xs text-[var(--fc-text)] outline-none"
                  >
                    <option value="">
                      All Projects ({projects.length})
                    </option>
                    {projects.map((proj) => (
                      <option key={proj.project_id} value={proj.project_id}>
                        {proj.project_id} ({proj.specs_count ?? 0})
                      </option>
                    ))}
                  </select>
                </label>
              ) : overview ? (
                <span className="fc-pill fc-pill-neutral fc-mono">
                  {overview.project_name}
                </span>
              ) : null}

              {/* Owner Filter (All / Mine / Discovered Owners) */}
              <div className="flex items-center gap-1.5">
                <label className="fc-panel flex items-center gap-1.5 px-2 py-1 text-xs">
                  <User className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
                  <select
                    aria-label="Filter by owner"
                    value={ownerMode}
                    onChange={(e) => {
                      setOwnerMode(e.target.value);
                      setSelectedRun(null);
                    }}
                    className="fc-mono cursor-pointer border-0 bg-transparent pr-1 text-xs text-[var(--fc-text)] outline-none"
                  >
                    <option value={OWNER_ALL}>All Owners</option>
                    <option value={OWNER_MINE}>
                      {myOwnerHandle.trim()
                        ? `Mine (@${myOwnerHandle.trim()})`
                        : "Mine"}
                    </option>
                    {ownerOptions.map((handle) => (
                      <option key={handle} value={handle}>
                        @{handle}
                      </option>
                    ))}
                  </select>
                </label>

                {ownerMode === OWNER_MINE && (
                  <input
                    type="text"
                    aria-label="My owner handle"
                    value={myOwnerHandle}
                    onChange={(e) => {
                      setMyOwnerHandle(e.target.value);
                      setSelectedRun(null);
                    }}
                    placeholder="your handle"
                    className="fc-panel fc-mono w-28 px-2 py-1 text-xs text-[var(--fc-text)] outline-none placeholder:text-[var(--fc-text-muted)]"
                  />
                )}
              </div>

              {overview && (
                <div className="hidden flex-wrap items-center gap-1.5 xl:flex">
                  <span className="fc-pill fc-pill-neutral fc-mono">
                    <GitBranch className="h-3 w-3 opacity-70" />
                    {overview.default_branch}
                  </span>
                  <span className="fc-pill fc-pill-neutral fc-mono">
                    {overview.runner} · {overview.host}
                  </span>
                </div>
              )}
            </div>
          </div>

          {/* 3-View Segmented Switcher (Specs / Runs / Harness) */}
          <nav
            aria-label="Primary console views"
            className="flex items-center gap-1 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-1"
          >
            <button
              type="button"
              onClick={() => setTab("specs")}
              className={`flex cursor-pointer items-center gap-1.5 rounded-md border px-3 py-1 text-xs font-medium transition-all ${
                tab === "specs"
                  ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)] shadow-2xs"
                  : "border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
              }`}
            >
              <Layers className="h-3.5 w-3.5" />
              <span>Specs</span>
              <span className="fc-mono text-[11px] opacity-70">
                {activePipelineCount}
              </span>
              {needsYouCount > 0 && (
                <span
                  className="fc-pill fc-pill-amber fc-mono !px-1.5 !py-0"
                  title={`${needsYouCount} spec(s) awaiting human action`}
                >
                  {needsYouCount}
                </span>
              )}
            </button>

            <button
              type="button"
              onClick={() => setTab("runs")}
              className={`flex cursor-pointer items-center gap-1.5 rounded-md border px-3 py-1 text-xs font-medium transition-all ${
                tab === "runs"
                  ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)] shadow-2xs"
                  : "border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
              }`}
            >
              <PlayCircle className="h-3.5 w-3.5" />
              <span>Runs</span>
              <span className="fc-mono text-[11px] opacity-70">
                {runs.length}
              </span>
              {activeRunsCount > 0 && (
                <span
                  className="fc-pill fc-pill-blue fc-mono !px-1.5 !py-0"
                  aria-label={`${activeRunsCount} live run(s)`}
                >
                  <span className="fc-live-dot inline-block h-1.5 w-1.5 rounded-full bg-[var(--fc-blue)]" />
                  {activeRunsCount}
                </span>
              )}
            </button>

            <button
              type="button"
              onClick={() => setTab("harness")}
              className={`flex cursor-pointer items-center gap-1.5 rounded-md border px-3 py-1 text-xs font-medium transition-all ${
                tab === "harness"
                  ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)] shadow-2xs"
                  : "border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
              }`}
            >
              <Activity className="h-3.5 w-3.5" />
              <span>Harness</span>
              <span className="fc-mono text-[11px] opacity-70">
                {unresolvedSuggestionsCount}
              </span>
            </button>
          </nav>

          {/* Live SSE Status, Refresh & Dual-Theme Toggle */}
          <div className="flex items-center gap-2">
            <span
              className={`fc-pill ${
                sseState === "live" ? "fc-pill-emerald" : "fc-pill-neutral"
              }`}
              title="Read-only console connected via Server-Sent Events"
            >
              <span
                className={`inline-block h-1.5 w-1.5 rounded-full ${
                  sseState === "live"
                    ? "fc-live-dot bg-[var(--fc-emerald)]"
                    : "bg-[var(--fc-text-muted)]"
                }`}
              />
              {sseState === "live" ? "Live SSE" : "Read-Only"}
            </span>

            <button
              type="button"
              onClick={() => void refreshAll({ reseedStream: sseState === "offline" })}
              aria-label="Refresh console data"
              className="fc-btn !p-1.5"
              title="Refresh data"
            >
              <RefreshCw className="h-3.5 w-3.5" />
            </button>

            <button
              type="button"
              onClick={toggleTheme}
              aria-label="Toggle theme"
              className="fc-btn !px-2.5 !py-1"
            >
              {theme === "light" ? (
                <>
                  <Moon className="h-3.5 w-3.5" />
                  <span>Dark</span>
                </>
              ) : (
                <>
                  <Sun className="h-3.5 w-3.5" />
                  <span>Light</span>
                </>
              )}
            </button>
          </div>
        </div>
      </header>

      {/* Main Content */}
      <main className="mx-auto max-w-[1440px] px-5 py-5">
        {error && (
          <div className="mb-4 rounded-lg border border-[var(--fc-rose-border)] bg-[var(--fc-rose-bg)] px-3.5 py-2.5 text-xs text-[var(--fc-rose)]">
            {error}
          </div>
        )}

        {tab === "specs" && (
          <SpecsView
            specs={specs}
            runs={runs}
            defaultBranch={overview?.default_branch ?? "main"}
            defaultMaxAutofixRounds={defaultMaxAutofixRounds}
            partition={partition}
            viewMode={viewMode}
            statusFilter={statusFilter}
            branchFilter={branchFilter}
            kindFilter={kindFilter}
            ownerFilter={effectiveOwner}
            ownerOptions={ownerOptions}
            searchQuery={searchQuery}
            showProjectBadge={showProjectBadges}
            onPartitionChange={handlePartitionChange}
            onViewModeChange={setViewMode}
            onStatusFilterChange={setStatusFilter}
            onBranchFilterChange={setBranchFilter}
            onKindFilterChange={setKindFilter}
            onOwnerFilterChange={handleOwnerFilterChange}
            onSearchQueryChange={setSearchQuery}
            onSelectSpec={handleSelectSpec}
            onOpenRun={handleOpenRun}
          />
        )}

        {tab === "runs" && (
          <RunsView
            runs={runs}
            selectedRunId={selectedRun?.id ?? null}
            selectedRunProjectId={
              selectedRun?.projectId ?? (selectedProject || null)
            }
            showProjectBadge={showProjectBadges}
            defaultMaxAutofixRounds={defaultMaxAutofixRounds}
            runEventRevisions={runEventRevisions}
            resetRevision={resetRevision}
            onSelectRun={(id, projectId) =>
              setSelectedRun({
                id,
                projectId: projectId ?? (selectedProject || null),
              })
            }
            onSelectSpec={handleSelectSpec}
          />
        )}

        {tab === "harness" && (
          <HarnessView
            harness={harness}
            overview={overview}
            activeProject={selectedProject || null}
            activeOwner={effectiveOwner || null}
            defaultMaxAutofixRounds={defaultMaxAutofixRounds}
            onSelectSpec={(id, projectId) =>
              handleSelectSpec(id, projectId ?? (selectedProject || null))
            }
            onOpenRun={(runId, projectId) =>
              handleOpenRun(runId, projectId ?? (selectedProject || null))
            }
          />
        )}
      </main>

      {/* Slide-Over Spec Contract Drawer */}
      <SpecDrawer
        spec={activeSpec}
        runs={runs}
        allSpecs={specs}
        showProjectBadge={showProjectBadges}
        researchEventRevision={
          activeSpec
            ? (researchEventRevisions[
                `${activeSpec.project_id ?? (selectedProject || null) ?? "default"}:${activeSpec.id}`
              ] ?? 0)
            : 0
        }
        resetRevision={resetRevision}
        onClose={() => setDrawerSpec(null)}
        onSelectSpec={(id, projectId) =>
          handleSelectSpec(
            id,
            projectId ?? activeSpec?.project_id ?? (selectedProject || null),
          )
        }
        onOpenRun={(runId, projectId) =>
          handleOpenRun(
            runId,
            projectId ?? activeSpec?.project_id ?? (selectedProject || null),
          )
        }
      />
    </div>
  );
}
