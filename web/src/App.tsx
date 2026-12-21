import {
  Activity,
  GitBranch,
  Kanban,
  Moon,
  PlayCircle,
  RefreshCw,
  Sun,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  apiClient,
  useLiveEvents,
  type HarnessSnapshot,
  type OverviewResponse,
  type RunRecord,
  type SpecView,
} from "./api/client";
import { SpecDrawer } from "./components/SpecDrawer";
import { BoardView } from "./views/BoardView";
import { HarnessView } from "./views/HarnessView";
import { RunsView } from "./views/RunsView";

type ActiveTab = "board" | "runs" | "harness";
type ThemeMode = "light" | "dark";

function readInitialTheme(): ThemeMode {
  if (typeof window === "undefined") return "light";
  const saved = window.localStorage?.getItem("fc-theme");
  if (saved === "dark" || saved === "light") return saved;
  return "light";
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
  const [tab, setTab] = useState<ActiveTab>("board");
  const [theme, setTheme] = useState<ThemeMode>(readInitialTheme);
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [specs, setSpecs] = useState<SpecView[]>([]);
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [harness, setHarness] = useState<HarnessSnapshot | null>(null);
  const [drawerSpecId, setDrawerSpecId] = useState<string | null>(null);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    try {
      window.localStorage?.setItem("fc-theme", theme);
    } catch {
      // Ignore storage errors in restricted environments
    }
  }, [theme]);

  const refreshAll = useCallback(async () => {
    try {
      const [ov, sp, rn, hs] = await Promise.all([
        apiClient.getOverview(),
        apiClient.listSpecs(),
        apiClient.listRuns(),
        apiClient.getHarness(),
      ]);
      setOverview(ov);
      setSpecs(sp);
      setRuns(rn);
      setHarness(hs);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load console data");
    }
  }, []);

  useEffect(() => {
    void refreshAll();
  }, [refreshAll]);

  const sseState = useLiveEvents(() => {
    void refreshAll();
  });

  const activeSpec = useMemo(
    () => specs.find((item) => item.id === drawerSpecId) ?? null,
    [specs, drawerSpecId],
  );

  const handleOpenRun = (runId: string) => {
    setDrawerSpecId(null);
    setSelectedRunId(runId);
    setTab("runs");
  };

  const toggleTheme = () => {
    setTheme((prev) => (prev === "light" ? "dark" : "light"));
  };

  return (
    <div className="min-h-screen text-[var(--fc-text)]">
      {/* Top Precision Command Header */}
      <header className="fc-header sticky top-0 z-30">
        <div className="mx-auto flex max-w-[1440px] flex-wrap items-center justify-between gap-3 px-5 py-2.5">
          {/* Project Identity */}
          <div className="flex items-center gap-2.5">
            <BrandMark />
            <div className="flex items-center gap-2">
              <span className="text-sm font-semibold tracking-tight">
                ForgeCruise
              </span>
              {overview && (
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="fc-pill fc-pill-neutral fc-mono">
                    {overview.project_name}
                  </span>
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
            onSelectSpec={(id) => setDrawerSpecId(id)}
            onOpenRun={handleOpenRun}
          />
        )}

        {tab === "runs" && (
          <RunsView
            runs={runs}
            selectedRunId={selectedRunId}
            onSelectRun={(id) => setSelectedRunId(id)}
            onSelectSpec={(id) => setDrawerSpecId(id)}
          />
        )}

        {tab === "harness" && (
          <HarnessView
            harness={harness}
            onSelectSpec={(id) => setDrawerSpecId(id)}
          />
        )}
      </main>

      {/* Slide-Over Spec Contract Drawer */}
      <SpecDrawer
        spec={activeSpec}
        onClose={() => setDrawerSpecId(null)}
        onSelectSpec={(id) => setDrawerSpecId(id)}
        onOpenRun={handleOpenRun}
      />
    </div>
  );
}
