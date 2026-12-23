import {
  Activity,
  BookOpen,
  Command,
  Compass,
  FileText,
  Layers,
  Moon,
  RefreshCw,
  Route,
  Search,
  Sun,
} from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  CommandPalette,
  type CommandPaletteNavigation,
} from "./components/CommandPalette";
import type {
  ExplorerData,
  ExplorerMeta,
  ThemeMode,
} from "./types/explorer";
import {
  readUrlState,
  writeUrlState,
  type ExplorerUrlState,
  type ExplorerView,
} from "./utils/urlState";
import { ArchitectureView } from "./views/ArchitectureView";
import {
  OverviewView,
  type OverviewNavigateOptions,
} from "./views/OverviewView";
import { PolicyLabView } from "./views/PolicyLabView";
import { ToursView } from "./views/ToursView";
import { TracePlayerView } from "./views/TracePlayerView";

const THEME_STORAGE_KEY = "forgecruise-explorer-theme";

function readInitialTheme(): ThemeMode {
  if (typeof window === "undefined") return "light";
  try {
    const saved = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    // ignore storage errors
  }
  if (
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-color-scheme: dark)").matches
  ) {
    return "dark";
  }
  return "light";
}

const NAV_TABS: Array<{
  id: ExplorerView;
  label: string;
  icon: typeof BookOpen;
}> = [
  { id: "overview", label: "总览", icon: BookOpen },
  { id: "architecture", label: "架构图谱", icon: Layers },
  { id: "tours", label: "实现链路", icon: Route },
  { id: "traces", label: "轨迹回放", icon: Activity },
  { id: "contracts", label: "契约与门控", icon: FileText },
];

const SUPPORTED_SCHEMA_VERSION = "1.0";

export function validateExplorerData(raw: unknown): ExplorerData {
  if (!raw || typeof raw !== "object") {
    throw new Error("explorer-data.json 顶层结构无效（需为 JSON 对象）");
  }
  const obj = raw as Record<string, unknown>;
  if (obj.schema_version !== SUPPORTED_SCHEMA_VERSION) {
    throw new Error(
      `explorer-data.json schema_version 不兼容：期望 ${SUPPORTED_SCHEMA_VERSION}，实际 ${String(obj.schema_version ?? "missing")}`,
    );
  }
  const requiredArrays = [
    "domains",
    "modules",
    "edges",
    "models",
    "cli_commands",
    "api_routes",
    "tours",
    "traces",
  ] as const;
  for (const key of requiredArrays) {
    if (!Array.isArray(obj[key])) {
      throw new Error(`explorer-data.json 缺少合法数组字段: ${key}`);
    }
  }
  if (!obj.stats || typeof obj.stats !== "object") {
    throw new Error("explorer-data.json 缺少合法对象字段: stats");
  }
  if (!obj.configs || typeof obj.configs !== "object") {
    throw new Error("explorer-data.json 缺少合法对象字段: configs");
  }
  return raw as ExplorerData;
}

export interface AppProps {
  initialData?: ExplorerData | null;
  initialMeta?: ExplorerMeta | null;
}

export function App({ initialData = null, initialMeta = null }: AppProps) {
  const [data, setData] = useState<ExplorerData | null>(initialData);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(initialData === null);
  const [explorerMeta, setExplorerMeta] = useState<ExplorerMeta | null>(
    initialMeta,
  );
  const [lastSyncedAt, setLastSyncedAt] = useState<number | null>(
    initialData ? Date.now() : null,
  );
  const [theme, setTheme] = useState<ThemeMode>(readInitialTheme);
  const [urlState, setUrlState] = useState<ExplorerUrlState>(readUrlState);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [focusedSymbolName, setFocusedSymbolName] = useState("");
  const [labSearchQuery, setLabSearchQuery] = useState("");

  // Sync theme to document attribute and localStorage
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      // ignore storage errors
    }
  }, [theme]);

  // Sync URL query params whenever navigation state updates
  useEffect(() => {
    writeUrlState(urlState);
  }, [urlState]);

  const fetchSeqRef = useRef(0);
  const fetchAbortRef = useRef<AbortController | null>(null);

  // Fetch explorer-data.json on startup if not provided via props
  const fetchExplorerData = useCallback(async () => {
    const seq = ++fetchSeqRef.current;
    fetchAbortRef.current?.abort();
    const controller =
      typeof AbortController !== "undefined" ? new AbortController() : null;
    fetchAbortRef.current = controller;
    try {
      setLoading(true);
      const res = await fetch(`/explorer-data.json?t=${Date.now()}`, {
        signal: controller?.signal,
      });
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}: 无法加载 explorer-data.json`);
      }
      const raw: unknown = await res.json();
      const payload = validateExplorerData(raw);
      if (seq !== fetchSeqRef.current) return;
      setData(payload);
      setError(null);
      setLastSyncedAt(Date.now());
    } catch (err) {
      if (seq !== fetchSeqRef.current) return;
      if (err instanceof DOMException && err.name === "AbortError") return;
      setError(
        err instanceof Error ? err.message : "加载架构数据失败，请重试",
      );
    } finally {
      if (seq === fetchSeqRef.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    return () => {
      fetchAbortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (initialData !== null) return;
    void fetchExplorerData();
  }, [initialData, fetchExplorerData]);

  // Probe dev-only `/__explorer/meta` once for local IDE links
  useEffect(() => {
    if (initialMeta !== null) return;
    let active = true;
    fetch("/__explorer/meta")
      .then((res) => (res.ok ? res.json() : null))
      .then((meta: ExplorerMeta | null) => {
        if (active && meta && meta.mode === "dev" && meta.repoRoot) {
          setExplorerMeta(meta);
        }
      })
      .catch(() => {
        // Static build or offline mode — safely omit local IDE links
      });
    return () => {
      active = false;
    };
  }, [initialMeta]);

  // Listen for Vite HMR custom data updates in dev mode
  useEffect(() => {
    const hot = import.meta.hot;
    if (!hot || typeof hot.on !== "function") return;
    const handler = () => {
      void fetchExplorerData();
    };
    hot.on("forgecruise:explorer-data-updated", handler);
    return () => {
      if (typeof hot.off === "function") {
        hot.off("forgecruise:explorer-data-updated", handler);
      }
    };
  }, [fetchExplorerData]);

  // Global Cmd+K / Ctrl+K shortcut for Command Palette
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setPaletteOpen((prev) => !prev);
      } else if (event.key === "Escape" && paletteOpen) {
        event.preventDefault();
        setPaletteOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [paletteOpen]);

  const updateUrl = useCallback((patch: Partial<ExplorerUrlState>) => {
    setUrlState((prev) => ({ ...prev, ...patch }));
  }, []);

  const handleNavigate = useCallback(
    (view: ExplorerView, options?: OverviewNavigateOptions) => {
      setUrlState((prev) => {
        const nextModule =
          options?.module !== undefined ? options.module : prev.module;
        const inferredRuntime =
          options?.runtime ??
          (options?.module
            ? options.module.startsWith("web/")
              ? "web"
              : "python"
            : prev.runtime);
        return {
          ...prev,
          view,
          zoom: options?.zoom ?? prev.zoom,
          module: nextModule,
          runtime: inferredRuntime,
          focus: options?.focus ?? prev.focus,
          loop: options?.loop !== undefined ? options.loop : prev.loop,
          tour: options?.tourId !== undefined ? options.tourId : prev.tour,
          step: options?.tourId !== undefined ? "" : prev.step,
          detail: options?.tourId !== undefined ? "" : prev.detail,
          trace: options?.traceId !== undefined ? options.traceId : prev.trace,
          cursor: options?.traceId !== undefined ? null : prev.cursor,
          lab: options?.lab ?? prev.lab,
          policy: options?.policy ?? prev.policy,
        };
      });
    },
    [],
  );

  const handleSelectTour = useCallback((tourId: string) => {
    setUrlState((prev) => ({
      ...prev,
      view: "tours",
      tour: tourId,
      step: "",
      detail: "",
    }));
  }, []);

  const handleSelectStep = useCallback((stepId: string) => {
    setUrlState((prev) => ({
      ...prev,
      step: stepId,
      detail: "",
    }));
  }, []);

  const handleSelectDetail = useCallback((detailId: string) => {
    setUrlState((prev) => ({
      ...prev,
      detail: detailId,
    }));
  }, []);

  const handleJumpToModule = useCallback(
    (modulePath: string, symbolName?: string) => {
      setFocusedSymbolName(symbolName ?? "");
      setUrlState((prev) => ({
        ...prev,
        view: "architecture",
        zoom: "graph",
        runtime: modulePath.startsWith("web/") ? "web" : "python",
        module: modulePath,
      }));
    },
    [],
  );

  const handleSelectTrace = useCallback((traceId: string) => {
    setUrlState((prev) => ({
      ...prev,
      view: "traces",
      trace: traceId,
      cursor: null,
    }));
  }, []);

  const handleCursorChange = useCallback((cursor: number) => {
    setUrlState((prev) => ({
      ...prev,
      cursor,
    }));
  }, []);

  const handleCommandSelect = useCallback((nav: CommandPaletteNavigation) => {
    setFocusedSymbolName(nav.focusSymbol ?? "");
    if (nav.labSearchQuery !== undefined) {
      setLabSearchQuery(nav.labSearchQuery);
    }
    setUrlState((prev) => {
      const targetMod = nav.urlPatch.module;
      const inferredRuntime =
        nav.urlPatch.runtime ??
        (targetMod
          ? targetMod.startsWith("web/")
            ? "web"
            : "python"
          : prev.runtime);
      return {
        ...prev,
        ...nav.urlPatch,
        runtime: inferredRuntime,
      };
    });
  }, []);

  return (
    <div className="min-h-screen">
      {/* Sticky Precision Topbar */}
      <header className="fc-header sticky top-0 z-40">
        <div className="mx-auto flex max-w-[1620px] flex-wrap items-center justify-between gap-3 px-4 py-2.5 sm:px-6">
          {/* Brand + Nav Tabs */}
          <div className="flex flex-wrap items-center gap-3">
            <button
              type="button"
              onClick={() => updateUrl({ view: "overview" })}
              className="flex cursor-pointer items-center gap-2 border-0 bg-transparent p-0 text-left"
            >
              <span className="flex h-7 w-7 items-center justify-center rounded-lg border border-[var(--fc-accent-border)] bg-[var(--fc-accent-bg)] text-[var(--fc-accent)]">
                <Compass className="h-4 w-4" />
              </span>
              <div className="leading-tight">
                <div className="text-[13px] font-semibold tracking-tight text-[var(--fc-text)]">
                  ForgeCruise Explorer
                </div>
                <div className="text-[10px] text-[var(--fc-text-muted)]">
                  本地交互式架构与源码浏览器
                </div>
              </div>
            </button>

            <nav
              aria-label="主导航"
              className="flex flex-wrap items-center gap-1 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-0.5"
            >
              {NAV_TABS.map((tab) => {
                const Icon = tab.icon;
                const active = urlState.view === tab.id;
                return (
                  <button
                    key={tab.id}
                    type="button"
                    aria-current={active ? "page" : undefined}
                    onClick={() => updateUrl({ view: tab.id })}
                    data-testid={`nav-tab-${tab.id}`}
                    className={`inline-flex cursor-pointer items-center gap-1.5 rounded-md border-0 px-2.5 py-1.5 text-[12px] font-medium transition-colors ${
                      active
                        ? "bg-[var(--fc-surface)] text-[var(--fc-accent)] shadow-xs"
                        : "bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                    }`}
                  >
                    <Icon className="h-3.5 w-3.5" />
                    <span>{tab.label}</span>
                  </button>
                );
              })}
            </nav>
          </div>

          {/* Right Controls: Live Metadata Badge, Cmd+K Trigger, Theme Toggle */}
          <div className="flex items-center gap-2">
            {data ? (
              <div
                data-testid="extraction-meta-badge"
                className="hidden items-center gap-1.5 rounded-full border border-[var(--fc-border)] bg-[var(--fc-surface-muted)] px-2.5 py-1 text-[11px] text-[var(--fc-text-secondary)] md:inline-flex"
                title={
                  lastSyncedAt
                    ? `最近同步时间：${new Date(lastSyncedAt).toLocaleTimeString()}`
                    : "实时抽取数据"
                }
              >
                <span className="h-2 w-2 rounded-full bg-[var(--fc-emerald)]" />
                <span className="fc-mono">
                  {data.stats.total_modules} 模块 ·{" "}
                  {data.stats.total_loc.toLocaleString()} LOC ·{" "}
                  {data.stats.total_symbols} 符号
                </span>
                {explorerMeta?.mode === "dev" ? (
                  <span className="fc-pill fc-pill-emerald px-1.5 py-0 text-[9.5px]">
                    DEV HMR
                  </span>
                ) : null}
              </div>
            ) : null}

            <button
              type="button"
              onClick={() => setPaletteOpen(true)}
              data-testid="cmdk-trigger"
              className="fc-btn px-2.5 py-1.5 text-[11.5px]"
              title="打开全局命令面板（Cmd+K / Ctrl+K）"
            >
              <Search className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
              <span className="hidden sm:inline">全局检索</span>
              <kbd className="fc-mono inline-flex items-center gap-0.5 rounded border border-[var(--fc-border)] bg-[var(--fc-surface-muted)] px-1 py-0 text-[10px] text-[var(--fc-text-muted)]">
                <Command className="h-2.5 w-2.5" />K
              </kbd>
            </button>

            <button
              type="button"
              onClick={() =>
                setTheme((prev) => (prev === "light" ? "dark" : "light"))
              }
              data-testid="theme-toggle"
              aria-label={theme === "light" ? "切换暗色主题" : "切换亮色主题"}
              className="fc-btn px-2.5 py-1.5 text-[11.5px]"
            >
              {theme === "light" ? (
                <>
                  <Moon className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
                  <span className="hidden sm:inline">暗色</span>
                </>
              ) : (
                <>
                  <Sun className="h-3.5 w-3.5 text-[var(--fc-amber)]" />
                  <span className="hidden sm:inline">亮色</span>
                </>
              )}
            </button>
          </div>
        </div>
      </header>

      {/* Main Content */}
      <main>
        {loading && !data ? (
          <div className="mx-auto flex max-w-md flex-col items-center gap-3 py-20 text-center">
            <RefreshCw className="h-6 w-6 animate-spin text-[var(--fc-accent)]" />
            <div className="text-[13px] font-medium text-[var(--fc-text)]">
              正在载入实时抽取的架构数据...
            </div>
          </div>
        ) : error && !data ? (
          <div className="mx-auto max-w-lg px-4 py-16">
            <div className="fc-panel space-y-3 p-6 text-center">
              <div className="text-[14px] font-semibold text-[var(--fc-rose)]">
                无法加载架构浏览器数据
              </div>
              <p className="m-0 text-[12.5px] text-[var(--fc-text-secondary)]">
                {error}
              </p>
              <button
                type="button"
                onClick={() => void fetchExplorerData()}
                className="fc-btn fc-btn-accent"
              >
                <RefreshCw className="h-3.5 w-3.5" />
                <span>重新加载</span>
              </button>
            </div>
          </div>
        ) : data ? (
          <>
            {urlState.view === "overview" ? (
              <OverviewView
                data={data}
                activeLoop={urlState.loop}
                onLoopChange={(loop) => updateUrl({ loop })}
                onNavigate={handleNavigate}
              />
            ) : null}

            {urlState.view === "architecture" ? (
              <ArchitectureView
                domains={data.domains}
                modules={data.modules}
                edges={data.edges}
                tours={data.tours}
                zoom={urlState.zoom}
                runtime={urlState.runtime}
                focusMode={urlState.focus}
                activeLoop={urlState.loop}
                selectedModulePath={urlState.module}
                focusedSymbolName={focusedSymbolName}
                theme={theme}
                explorerMeta={explorerMeta}
                onZoomChange={(zoom) => updateUrl({ zoom })}
                onRuntimeChange={(runtime) => updateUrl({ runtime })}
                onFocusModeChange={(focus) => updateUrl({ focus })}
                onLoopChange={(loop) => updateUrl({ loop })}
                onSelectModule={(modulePath) => {
                  setFocusedSymbolName("");
                  updateUrl({ module: modulePath });
                }}
                onJumpToTour={handleSelectTour}
              />
            ) : null}

            {urlState.view === "tours" ? (
              <ToursView
                tours={data.tours}
                selectedTourId={urlState.tour}
                selectedStepId={urlState.step}
                selectedDetailId={urlState.detail}
                theme={theme}
                explorerMeta={explorerMeta}
                onSelectTour={handleSelectTour}
                onSelectStep={handleSelectStep}
                onSelectDetail={handleSelectDetail}
                onJumpToModule={handleJumpToModule}
                onJumpToTrace={handleSelectTrace}
                onGoToArchitecture={() =>
                  handleNavigate("architecture", { zoom: "panorama" })
                }
              />
            ) : null}

            {urlState.view === "traces" ? (
              <TracePlayerView
                traces={data.traces}
                tours={data.tours}
                selectedTraceId={urlState.trace}
                cursor={urlState.cursor}
                onSelectTrace={handleSelectTrace}
                onCursorChange={handleCursorChange}
                onJumpToTour={handleSelectTour}
                onJumpToModule={handleJumpToModule}
              />
            ) : null}

            {urlState.view === "contracts" ? (
              <PolicyLabView
                configs={data.configs}
                models={data.models}
                cliCommands={data.cli_commands}
                apiRoutes={data.api_routes}
                policyAnchors={data.policy_anchors}
                activeLabTab={urlState.lab}
                activePolicy={urlState.policy}
                initialSearchQuery={labSearchQuery}
                theme={theme}
                explorerMeta={explorerMeta}
                onLabTabChange={(lab) => updateUrl({ lab })}
                onPolicyChange={(policy) => updateUrl({ policy })}
                onJumpToModule={handleJumpToModule}
              />
            ) : null}
          </>
        ) : null}
      </main>

      {/* Global Cmd+K / Ctrl+K Command Palette */}
      {data ? (
        <CommandPalette
          open={paletteOpen}
          data={data}
          onClose={() => setPaletteOpen(false)}
          onSelect={handleCommandSelect}
        />
      ) : null}
    </div>
  );
}
