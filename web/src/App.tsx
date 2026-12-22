import {
  Activity,
  FolderGit2,
  GitBranch,
  Kanban,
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
import { BoardView } from "./views/BoardView";
import { HarnessView } from "./views/HarnessView";
import { RunsView } from "./views/RunsView";

type ActiveTab = "board" | "runs" | "harness";
type ThemeMode = "light" | "dark";

const OWNER_STORAGE_KEY = "fc-owner-handle";
const OWNER_ALL = "__all__";
const OWNER_MINE = "__mine__";

interface SpecSelection {
  id: string;
  projectId?: string | null;
}

interface RunSelection {
  id: string;
  projectId?: string | null;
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

function readInitialUrlFilters(): { project: string; ownerMode: string } {
  if (typeof window === "undefined") {
    return { project: "", ownerMode: OWNER_ALL };
  }
  const params = new URLSearchParams(window.location.search);
  const project = params.get("project")?.trim() ?? "";
  const rawOwner = params.get("owner")?.trim() ?? "";
  if (!rawOwner) {
    return { project, ownerMode: OWNER_ALL };
  }
  const savedMine = readSavedMyOwner();
  if (
    rawOwner.toLowerCase() === "me" ||
    (savedMine && rawOwner.toLowerCase() === savedMine.toLowerCase())
  ) {
    return { project, ownerMode: OWNER_MINE };
  }
  return { project, ownerMode: rawOwner };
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
  const initialFilters = useMemo(() => readInitialUrlFilters(), []);
  const [tab, setTab] = useState<ActiveTab>("board");
  const [theme, setTheme] = useState<ThemeMode>(readInitialTheme);
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [selectedProject, setSelectedProject] = useState<string>(initialFilters.project);
  const [ownerMode, setOwnerMode] = useState<string>(initialFilters.ownerMode);
  const [myOwnerHandle, setMyOwnerHandle] = useState<string>(readSavedMyOwner);
  const [discoveredOwners, setDiscoveredOwners] = useState<string[]>([]);

  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [specs, setSpecs] = useState<SpecView[]>([]);
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [harness, setHarness] = useState<HarnessSnapshot | null>(null);
  const [drawerSpec, setDrawerSpec] = useState<SpecSelection | null>(null);
  const [selectedRun, setSelectedRun] = useState<RunSelection | null>(null);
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

  // Sync active project & owner filters with URL query parameters (?project=...&owner=...)
  useEffect(() => {
    if (typeof window === "undefined") return;
    try {
      const url = new URL(window.location.href);
      if (selectedProject) {
        url.searchParams.set("project", selectedProject);
      } else {
        url.searchParams.delete("project");
      }
      if (effectiveOwner) {
        url.searchParams.set("owner", effectiveOwner);
      } else {
        url.searchParams.delete("owner");
      }
      const nextSearch = url.searchParams.toString();
      const nextUrl = `${url.pathname}${nextSearch ? `?${nextSearch}` : ""}${url.hash}`;
      window.history.replaceState(null, "", nextUrl);
    } catch {
      // Ignore history errors in restricted environments
    }
  }, [selectedProject, effectiveOwner]);

  const requestSeqRef = useRef(0);

  const refreshAll = useCallback(async () => {
    const reqSeq = ++requestSeqRef.current;
    try {
      const [projList, ov, sp, rn, hs] = await Promise.all([
        apiClient.listProjects().catch(() => [] as ProjectSummary[]),
        apiClient.getOverview(activeFilters),
        apiClient.listSpecs(activeFilters),
        apiClient.listRuns(activeFilters),
        apiClient.getHarness(activeFilters),
      ]);
      if (reqSeq !== requestSeqRef.current) {
        return;
      }
      const normalizedProjects = Array.isArray(projList) ? projList : [];
      setProjects(normalizedProjects);
      setOverview(ov);
      setSpecs(sp);
      setRuns(rn);
      setHarness(hs);

      setDiscoveredOwners((prev) => {
        const merged = new Set(prev);
        for (const item of sp) {
          if (item.owner && item.owner.trim()) {
            merged.add(item.owner.trim());
          }
        }
        return Array.from(merged).sort((a, b) => a.localeCompare(b));
      });
      setError(null);
    } catch (err) {
      if (reqSeq !== requestSeqRef.current) {
        return;
      }
      setError(err instanceof Error ? err.message : "Failed to load console data");
    }
  }, [activeFilters]);

  useEffect(() => {
    void refreshAll();
  }, [refreshAll]);

  const sseState = useLiveEvents(() => {
    void refreshAll();
  }, activeFilters);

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

  const handleSelectSpec = (specId: string, projectId?: string | null) => {
    setDrawerSpec({ id: specId, projectId: projectId ?? selectedProject ?? null });
  };

  const handleOpenRun = (runId: string, projectId?: string | null) => {
    setDrawerSpec(null);
    setSelectedRun({ id: runId, projectId: projectId ?? selectedProject ?? null });
    setTab("runs");
  };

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

          {/* 3-View Segmented Switcher */}
          <nav
            aria-label="Primary console views"
            className="flex items-center gap-1 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-1"
          >
            <button
              type="button"
              onClick={() => setTab("board")}
              className={`flex cursor-pointer items-center gap-1.5 rounded-md border px-3 py-1 text-xs font-medium transition-all ${
                tab === "board"
                  ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)] shadow-2xs"
                  : "border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
              }`}
            >
              <Kanban className="h-3.5 w-3.5" />
              <span>Board</span>
              <span className="fc-mono text-[11px] opacity-70">
                {specs.length}
              </span>
              {(overview?.needs_you_count ?? 0) > 0 && (
                <span className="fc-pill fc-pill-amber fc-mono !px-1.5 !py-0">
                  {overview?.needs_you_count}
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
                {harness?.suggestions?.length ?? 0}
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

        {tab === "board" && (
          <BoardView
            specs={specs}
            showProjectBadge={showProjectBadges}
            onSelectSpec={handleSelectSpec}
            onOpenRun={handleOpenRun}
          />
        )}

        {tab === "runs" && (
          <RunsView
            runs={runs}
            selectedRunId={selectedRun?.id ?? null}
            selectedRunProjectId={selectedRun?.projectId ?? (selectedProject || null)}
            showProjectBadge={showProjectBadges}
            onSelectRun={(id, projectId) =>
              setSelectedRun({ id, projectId: projectId ?? selectedProject ?? null })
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
          />
        )}
      </main>

      {/* Slide-Over Spec Contract Drawer */}
      <SpecDrawer
        spec={activeSpec}
        showProjectBadge={showProjectBadges}
        onClose={() => setDrawerSpec(null)}
        onSelectSpec={(id) => handleSelectSpec(id, activeSpec?.project_id ?? selectedProject ?? null)}
        onOpenRun={(runId) => handleOpenRun(runId, activeSpec?.project_id ?? selectedProject ?? null)}
      />
    </div>
  );
}
