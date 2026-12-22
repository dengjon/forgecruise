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
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  apiClient,
  useLiveEvents,
  type HarnessSnapshot,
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
  overview: boolean;
  specs: boolean;
  runs: boolean;
  harness: boolean;
}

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

function scopeForEventType(eventType: string): RefreshScope {
  const normalized = eventType.trim().toLowerCase();
  if (normalized.startsWith("run.")) {
    return { overview: true, specs: true, runs: true, harness: false };
  }
  if (normalized === "lesson.updated" || normalized.startsWith("lesson.")) {
    return { overview: false, specs: false, runs: false, harness: true };
  }
  if (normalized.startsWith("spec.")) {
    return { overview: true, specs: true, runs: false, harness: false };
  }
  if (normalized.startsWith("pr.") || normalized.startsWith("handoff.")) {
    return { overview: true, specs: true, runs: true, harness: false };
  }
  return { overview: true, specs: true, runs: true, harness: true };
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
  const [error, setError] = useState<string | null>(null);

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

  const scopeEpochRef = useRef(0);

  const mergeDiscoveredOwners = useCallback((loadedSpecs: SpecView[]) => {
    setDiscoveredOwners((prev) => {
      const merged = new Set(prev);
      for (const item of loadedSpecs) {
        if (item.owner && item.owner.trim()) {
          merged.add(item.owner.trim());
        }
      }
      return Array.from(merged).sort((a, b) => a.localeCompare(b));
    });
  }, []);

  const refreshAll = useCallback(async () => {
    const epoch = ++scopeEpochRef.current;
    try {
      const [projList, ov, sp, rn, hs] = await Promise.all([
        apiClient.listProjects().catch(() => [] as ProjectSummary[]),
        apiClient.getOverview(activeFilters),
        apiClient.listSpecs({ ...activeFilters, includeBody: false }),
        apiClient.listRuns(activeFilters),
        apiClient.getHarness(activeFilters),
      ]);
      if (epoch !== scopeEpochRef.current) {
        return;
      }
      const normalizedProjects = Array.isArray(projList) ? projList : [];
      setProjects(normalizedProjects);
      setOverview(ov);
      setSpecs(sp);
      setRuns(rn);
      setHarness(hs);
      mergeDiscoveredOwners(sp);
      setError(null);
    } catch (err) {
      if (epoch !== scopeEpochRef.current) {
        return;
      }
      setError(err instanceof Error ? err.message : "Failed to load console data");
    }
  }, [activeFilters, mergeDiscoveredOwners]);

  const refreshScoped = useCallback(
    async (scope: RefreshScope) => {
      const epoch = scopeEpochRef.current;
      try {
        const tasks: Array<Promise<void>> = [];

        if (scope.overview) {
          tasks.push(
            apiClient.getOverview(activeFilters).then((ov) => {
              if (epoch === scopeEpochRef.current) {
                setOverview(ov);
              }
            }),
          );
        }
        if (scope.specs) {
          tasks.push(
            apiClient
              .listSpecs({ ...activeFilters, includeBody: false })
              .then((sp) => {
                if (epoch === scopeEpochRef.current) {
                  setSpecs(sp);
                  mergeDiscoveredOwners(sp);
                }
              }),
          );
        }
        if (scope.runs) {
          tasks.push(
            apiClient.listRuns(activeFilters).then((rn) => {
              if (epoch === scopeEpochRef.current) {
                setRuns(rn);
              }
            }),
          );
        }
        if (scope.harness) {
          tasks.push(
            apiClient.getHarness(activeFilters).then((hs) => {
              if (epoch === scopeEpochRef.current) {
                setHarness(hs);
              }
            }),
          );
        }

        await Promise.all(tasks);
        if (epoch === scopeEpochRef.current) {
          setError(null);
        }
      } catch (err) {
        if (epoch === scopeEpochRef.current) {
          setError(
            err instanceof Error ? err.message : "Failed to refresh console data",
          );
        }
      }
    },
    [activeFilters, mergeDiscoveredOwners],
  );

  useEffect(() => {
    void refreshAll();
  }, [refreshAll]);

  // Debounced (~300ms) & event-scoped SSE refresh
  const pendingScopeRef = useRef<RefreshScope>({
    overview: false,
    specs: false,
    runs: false,
    harness: false,
  });
  const debounceTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (debounceTimerRef.current !== null) {
        window.clearTimeout(debounceTimerRef.current);
        debounceTimerRef.current = null;
      }
      pendingScopeRef.current = {
        overview: false,
        specs: false,
        runs: false,
        harness: false,
      };
    };
  }, [activeFilters]);

  const handleSseEvent = useCallback(
    (eventType: string) => {
      const next = scopeForEventType(eventType);
      const pending = pendingScopeRef.current;
      pending.overview = pending.overview || next.overview;
      pending.specs = pending.specs || next.specs;
      pending.runs = pending.runs || next.runs;
      pending.harness = pending.harness || next.harness;

      if (debounceTimerRef.current !== null) {
        window.clearTimeout(debounceTimerRef.current);
      }
      debounceTimerRef.current = window.setTimeout(() => {
        const toRun = { ...pendingScopeRef.current };
        pendingScopeRef.current = {
          overview: false,
          specs: false,
          runs: false,
          harness: false,
        };
        debounceTimerRef.current = null;
        void refreshScoped(toRun);
      }, SSE_DEBOUNCE_MS);
    },
    [refreshScoped],
  );

  const sseState = useLiveEvents(handleSseEvent, activeFilters);

  const activeSpec = useMemo(() => {
    if (!drawerSpec) return null;
    if (drawerSpec.projectId) {
      const exact = specs.find(
        (item) =>
          item.id === drawerSpec.id && item.project_id === drawerSpec.projectId,
      );
      if (exact) return exact;
    }
    return specs.find((item) => item.id === drawerSpec.id) ?? null;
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
    setDrawerSpec({ id: specId, projectId: projectId ?? selectedProject ?? null });
  };

  const handleOpenRun = (runId: string, projectId?: string | null) => {
    setDrawerSpec(null);
    setSelectedRun({ id: runId, projectId: projectId ?? selectedProject ?? null });
    setTab("runs");
  };

  const handleOwnerFilterChange = useCallback(
    (nextOwner: string) => {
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
                    onChange={(e) => setOwnerMode(e.target.value)}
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
                    onChange={(e) => setMyOwnerHandle(e.target.value)}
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
              onClick={() => void refreshAll()}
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
            onSelectRun={(id, projectId) =>
              setSelectedRun({
                id,
                projectId: projectId ?? selectedProject ?? null,
              })
            }
            onSelectSpec={handleSelectSpec}
          />
        )}

        {tab === "harness" && (
          <HarnessView
            harness={harness}
            activeProject={selectedProject || null}
            activeOwner={effectiveOwner || null}
            onSelectSpec={(id) => handleSelectSpec(id, selectedProject || null)}
            onOpenRun={(runId, projectId) =>
              handleOpenRun(runId, projectId ?? selectedProject ?? null)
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
        onClose={() => setDrawerSpec(null)}
        onSelectSpec={(id, projectId) =>
          handleSelectSpec(id, projectId ?? activeSpec?.project_id ?? selectedProject ?? null)
        }
        onOpenRun={(runId, projectId) =>
          handleOpenRun(runId, projectId ?? activeSpec?.project_id ?? selectedProject ?? null)
        }
      />
    </div>
  );
}
