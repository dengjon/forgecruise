import {
  ArrowRight,
  BookOpen,
  Code2,
  Compass,
  GitBranch,
  Layers,
  Network,
  Route,
  ShieldCheck,
  Terminal,
} from "lucide-react";
import type { ExplorerData } from "../types/explorer";
import type { ArchitectureZoom, ExplorerView } from "../utils/urlState";
import { SafeMarkdown } from "../utils/markdown";

interface OverviewViewProps {
  data: ExplorerData;
  onNavigate: (
    view: ExplorerView,
    options?: { zoom?: ArchitectureZoom; tourId?: string },
  ) => void;
}

export function OverviewView({ data, onNavigate }: OverviewViewProps) {
  const { stats, domains, tours, traces } = data;

  const statCards = [
    {
      label: "核心源码模块",
      value: `${stats.total_modules}`,
      sub: `Python ${stats.python_modules} · Web ${stats.web_modules}`,
      icon: Layers,
      pillClass: "fc-pill-accent",
    },
    {
      label: "实时提取代码行",
      value: stats.total_loc.toLocaleString(),
      sub: `Python ${stats.python_loc.toLocaleString()} · Web ${stats.web_loc.toLocaleString()}`,
      icon: Code2,
      pillClass: "fc-pill-blue",
    },
    {
      label: "AST 符号与依赖边",
      value: `${stats.total_symbols}`,
      sub: `${stats.total_edges} 条模块 import 边`,
      icon: Network,
      pillClass: "fc-pill-emerald",
    },
    {
      label: "契约 / CLI / 只读 API",
      value: `${stats.total_models + stats.total_enums}`,
      sub: `${stats.total_cli_commands} CLI · ${stats.total_api_routes} GET API`,
      icon: Terminal,
      pillClass: "fc-pill-amber",
    },
  ];

  return (
    <div className="mx-auto max-w-[1380px] space-y-5 px-4 py-5 sm:px-6">
      {/* Hero Banner */}
      <section className="fc-panel relative overflow-hidden p-5 sm:p-6">
        <div className="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between">
          <div className="max-w-3xl space-y-2">
            <div className="flex flex-wrap items-center gap-2">
              <span className="fc-pill fc-pill-accent">
                <Compass className="h-3 w-3" />
                Live AST 驱动架构浏览器
              </span>
              <span className="fc-pill fc-pill-emerald">
                <ShieldCheck className="h-3 w-3" />
                零静态漂移 · 与源码实时同步
              </span>
              <span className="fc-pill fc-pill-neutral fc-mono">
                Schema {data.schema_version}
              </span>
            </div>
            <h1 className="m-0 text-xl font-semibold tracking-tight text-[var(--fc-text)] sm:text-2xl">
              ForgeCruise 交互式架构与源码浏览器
            </h1>
            <p className="m-0 text-[13px] text-[var(--fc-text-secondary)]">
              直接从仓库内 <code className="fc-mono">forgecruise/</code>、
              <code className="fc-mono">web/src/</code> 与{" "}
              <code className="fc-mono">docs/zh/</code>{" "}
              实时抽取模块依赖图、AST 符号边界、双粒度特性实现链路与真实控制面运行轨迹。
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2.5">
            <button
              type="button"
              onClick={() =>
                onNavigate("architecture", { zoom: "panorama" })
              }
              className="fc-btn fc-btn-accent px-3.5 py-2 text-[12.5px]"
            >
              <Layers className="h-3.5 w-3.5" />
              <span>探索 5 领域全景</span>
              <ArrowRight className="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              onClick={() => onNavigate("architecture", { zoom: "graph" })}
              className="fc-btn px-3.5 py-2 text-[12.5px]"
            >
              <GitBranch className="h-3.5 w-3.5 text-[var(--fc-blue)]" />
              <span>打开 AST 依赖图</span>
            </button>
            <button
              type="button"
              onClick={() => onNavigate("tours")}
              className="fc-btn px-3.5 py-2 text-[12.5px]"
            >
              <Route className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
              <span>
                实现链路剧场
                {tours.length > 0 ? ` (${tours.length})` : ""}
              </span>
            </button>
          </div>
        </div>

        {/* Live metrics strip */}
        <div className="mt-5 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          {statCards.map((card) => {
            const Icon = card.icon;
            return (
              <div
                key={card.label}
                className="fc-panel-muted flex items-start justify-between gap-3 p-3.5"
              >
                <div className="space-y-1">
                  <div className="text-[11.5px] font-medium text-[var(--fc-text-muted)]">
                    {card.label}
                  </div>
                  <div className="fc-mono text-xl font-semibold tracking-tight text-[var(--fc-text)]">
                    {card.value}
                  </div>
                  <div className="fc-mono text-[11px] text-[var(--fc-text-secondary)]">
                    {card.sub}
                  </div>
                </div>
                <span className={`fc-pill ${card.pillClass} p-1.5`}>
                  <Icon className="h-3.5 w-3.5" />
                </span>
              </div>
            );
          })}
        </div>
      </section>

      {/* Main content grid: Overview Markdown + Quick Jump Domain Strip */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
        <article className="fc-panel p-5 sm:p-6 lg:col-span-8">
          <div className="mb-4 flex items-center justify-between border-b border-[var(--fc-border)] pb-3">
            <div className="flex items-center gap-2">
              <BookOpen className="h-4 w-4 text-[var(--fc-accent)]" />
              <span className="text-[13px] font-semibold text-[var(--fc-text)]">
                第一性原理与架构总览
              </span>
            </div>
            <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
              docs/zh/README.md
            </span>
          </div>
          <SafeMarkdown markdown={data.overview_markdown} />
        </article>

        <aside className="space-y-4 lg:col-span-4">
          <div className="fc-panel p-4">
            <div className="mb-3 flex items-center justify-between">
              <h2 className="m-0 text-[13px] font-semibold text-[var(--fc-text)]">
                五大架构领域速览
              </h2>
              <button
                type="button"
                onClick={() =>
                  onNavigate("architecture", { zoom: "panorama" })
                }
                className="fc-btn px-2 py-1 text-[11px]"
              >
                进入图谱
              </button>
            </div>
            <div className="space-y-2">
              {domains.map((dom) => (
                <button
                  key={dom.id}
                  type="button"
                  onClick={() =>
                    onNavigate("architecture", { zoom: "panorama" })
                  }
                  className="fc-card fc-card-interactive block w-full p-3 text-left"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[12.5px] font-semibold text-[var(--fc-text)]">
                      {dom.order}. {dom.name_zh}
                    </span>
                    <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                      {dom.module_count} 模块
                    </span>
                  </div>
                  <div className="mt-1 text-[11px] text-[var(--fc-text-secondary)]">
                    {dom.subtitle_zh}
                  </div>
                </button>
              ))}
            </div>
          </div>

          <div className="fc-panel p-4">
            <h2 className="m-0 text-[13px] font-semibold text-[var(--fc-text)]">
              实时抽取资产清单
            </h2>
            <div className="mt-3 space-y-2 text-[12px] text-[var(--fc-text-secondary)]">
              <div className="flex items-center justify-between">
                <span>双粒度实现链路（Tours）</span>
                <span className="fc-pill fc-pill-accent fc-mono">
                  {tours.length} 条
                </span>
              </div>
              <div className="flex items-center justify-between">
                <span>真实控制面实录轨迹（Golden Traces）</span>
                <span className="fc-pill fc-pill-emerald fc-mono">
                  {traces.length} 条
                </span>
              </div>
              <div className="flex items-center justify-between">
                <span>Pydantic 模型与枚举</span>
                <span className="fc-pill fc-pill-blue fc-mono">
                  {stats.total_models} / {stats.total_enums}
                </span>
              </div>
              <div className="flex items-center justify-between">
                <span>只读 /api/* 端点</span>
                <span className="fc-pill fc-pill-amber fc-mono">
                  {stats.total_api_routes} GET
                </span>
              </div>
            </div>
          </div>
        </aside>
      </div>
    </div>
  );
}
