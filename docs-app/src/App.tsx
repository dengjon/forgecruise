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
  ShieldCheck,
  Sun,
  X,
} from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import type {
  ExplorerData,
  ExplorerMeta,
  ThemeMode,
} from "./types/explorer";
import {
  readUrlState,
  writeUrlState,
  type ArchitectureZoom,
  type ExplorerUrlState,
  type ExplorerView,
} from "./utils/urlState";
import { ArchitectureView } from "./views/ArchitectureView";
import { OverviewView } from "./views/OverviewView";
import { ToursView } from "./views/ToursView";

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

interface ScaffoldPlaceholderProps {
  title: string;
  badge: string;
  description: string;
  metrics: { label: string; value: string }[];
  onGoBack: () => void;
}

function ScaffoldPlaceholder({
  title,
  badge,
  description,
  metrics,
  onGoBack,
}: ScaffoldPlaceholderProps) {
  return (
    <div
      className="mx-auto max-w-[960px] px-4 py-10 sm:px-6"
      data-testid="scaffold-placeholder"
    >
      <div className="fc-panel p-7">
        <div className="flex flex-wrap items-center gap-2">
          <span className="fc-pill fc-pill-amber">{badge}</span>
          <span className="fc-pill fc-pill-neutral">数据管线已实时提取</span>
        </div>
        <h2 className="m-0 mt-3 text-lg font-semibold text-[var(--fc-text)]">
          {title}
        </h2>
        <p className="mt-2 text-[13px] text-[var(--fc-text-secondary)]">
          {description}
        </p>
        <div className="mt-5 grid grid-cols-1 gap-3 sm:grid-cols-3">
          {metrics.map((m) => (
            <div key={m.label} className="fc-panel-muted p-3">
              <div className="text-[11px] text-[var(--fc-text-muted)]">
                {m.label}
              </div>
              <div className="fc-mono mt-1 text-lg font-semibold text-[var(--fc-text)]">
                {m.value}
              </div>
            </div>
          ))}
        </div>
        <div className="mt-5">
          <button
            type="button"
            onClick={onGoBack}
            className="fc-btn fc-btn-accent px-3.5 py-1.5 text-[12px]"
          >
            <Layers className="h-3.5 w-3.5" />
            <span>返回架构图谱</span>
          </button>
        </div>
      </div>
    </div>
  );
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

  // Fetch explorer-data.json on startup if not provided via props
  const fetchExplorerData = useCallback(async () => {
    try {
      setLoading(true);
      const res = await fetch(`/explorer-data.json?t=${Date.now()}`);
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}: 无法加载 explorer-data.json`);
      }
      const payload = (await res.json()) as ExplorerData;
      setData(payload);
      setError(null);
      setLastSyncedAt(Date.now());
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "加载架构数据失败，请重试",
      );
    } finally {
      setLoading(false);
    }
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

  // Global Cmd+K / Ctrl+K shortcut for Command Palette scaffold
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
    (
      view: ExplorerView,
      options?: { zoom?: ArchitectureZoom; tourId?: string },
    ) => {
      setUrlState((prev) => ({
        ...prev,
        view,
        zoom: options?.zoom ?? prev.zoom,
        tour: options?.tourId ?? prev.tour,
      }));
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

  const handleJumpToModule = useCallback((modulePath: string) => {
    setUrlState((prev) => ({
      ...prev,
      view: "architecture",
      zoom: "graph",
      module: modulePath,
    }));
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
              <OverviewView data={data} onNavigate={handleNavigate} />
            ) : null}

            {urlState.view === "architecture" ? (
              <ArchitectureView
                domains={data.domains}
                modules={data.modules}
                edges={data.edges}
                tours={data.tours}
                zoom={urlState.zoom}
                selectedModulePath={urlState.module}
                theme={theme}
                explorerMeta={explorerMeta}
                onZoomChange={(zoom) => updateUrl({ zoom })}
                onSelectModule={(modulePath) => updateUrl({ module: modulePath })}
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
                onGoToArchitecture={() =>
                  handleNavigate("architecture", { zoom: "panorama" })
                }
              />
            ) : null}

            {urlState.view === "traces" ? (
              <ScaffoldPlaceholder
                title="真实控制面轨迹回放器（Trace Player）"
                badge="预留视图 · 即将就绪"
                description="数据提取管线已实时录制四条基于真实 WorkflowEngine / ReviewOrchestrator / ConcurrentScheduler 的确定性 Golden Traces；交互式时间轴回放、事件账本与审收敛差分面板将在后续迭代接入。"
                metrics={[
                  {
                    label: "已录制 Golden Traces",
                    value: `${data.traces.length} 条`,
                  },
                  {
                    label: "覆盖控制面 Run 样本",
                    value: `${data.traces.reduce((s, t) => s + t.runs.length, 0)} 个`,
                  },
                  {
                    label: "时间线步骤与事件",
                    value: `${data.traces.reduce((s, t) => s + t.timeline_steps.length, 0)} 步`,
                  },
                ]}
                onGoBack={() =>
                  handleNavigate("architecture", { zoom: "panorama" })
                }
              />
            ) : null}

            {urlState.view === "contracts" ? (
              <ScaffoldPlaceholder
                title="契约目录、CLI 树与四道门控实验台（Contracts & Policy Lab）"
                badge="预留视图 · 即将就绪"
                description="提取管线已自动内省全部 Pydantic 领域模型、五层配置覆盖链、Typer CLI 子命令与 100% 只读 FastAPI /api/* 路由；完整交互式契约检索与门控推演实验台将在后续迭代接入。"
                metrics={[
                  {
                    label: "Pydantic 模型 / 枚举",
                    value: `${data.stats.total_models} / ${data.stats.total_enums}`,
                  },
                  {
                    label: "Typer CLI 子命令",
                    value: `${data.stats.total_cli_commands} 条`,
                  },
                  {
                    label: "只读 GET /api/* 端点",
                    value: `${data.stats.total_api_routes} 个`,
                  },
                ]}
                onGoBack={() =>
                  handleNavigate("architecture", { zoom: "panorama" })
                }
              />
            ) : null}
          </>
        ) : null}
      </main>

      {/* Cmd+K Command Palette Scaffold Modal */}
      {paletteOpen ? (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="全局命令面板占位"
          data-testid="cmdk-scaffold-modal"
          className="fixed inset-0 z-50 flex items-start justify-center bg-black/45 px-4 pt-24 backdrop-blur-xs"
          onClick={() => setPaletteOpen(false)}
        >
          <div
            className="fc-panel w-full max-w-lg overflow-hidden"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-4 py-3">
              <div className="flex items-center gap-2">
                <Search className="h-4 w-4 text-[var(--fc-accent)]" />
                <span className="text-[13px] font-semibold text-[var(--fc-text)]">
                  全局命令面板（Cmd+K）
                </span>
                <span className="fc-pill fc-pill-amber text-[10px]">
                  预留入口
                </span>
              </div>
              <button
                type="button"
                onClick={() => setPaletteOpen(false)}
                aria-label="关闭命令面板"
                className="fc-btn p-1"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
            <div className="space-y-3 p-4 text-[12.5px] text-[var(--fc-text-secondary)]">
              <p className="m-0">
                跨模块、AST 符号、Walkthrough Tour、CLI 子命令与 Pydantic 契约的模糊检索面板已预留快捷键入口，现可快速跳转核心视图：
              </p>
              <div className="grid grid-cols-2 gap-2">
                {NAV_TABS.map((tab) => {
                  const Icon = tab.icon;
                  return (
                    <button
                      key={tab.id}
                      type="button"
                      onClick={() => {
                        updateUrl({ view: tab.id });
                        setPaletteOpen(false);
                      }}
                      className="fc-btn justify-start px-3 py-2 text-[12px]"
                    >
                      <Icon className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
                      <span>前往 {tab.label}</span>
                    </button>
                  );
                })}
              </div>
              <div className="flex items-center gap-1.5 pt-1 text-[11px] text-[var(--fc-text-muted)]">
                <ShieldCheck className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
                <span>纯本地只读架构浏览器，所有数据源自仓内实时 AST 提取</span>
              </div>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
