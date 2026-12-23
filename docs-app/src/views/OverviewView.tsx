import {
  Activity,
  ArrowRight,
  BookOpen,
  Clock,
  Code2,
  Compass,
  FileText,
  GitBranch,
  Layers,
  Route,
  ShieldCheck,
  Sparkles,
} from "lucide-react";
import { useMemo } from "react";
import type { ExplorerData } from "../types/explorer";
import { getDomainStyle } from "../utils/domainStyles";
import { SafeMarkdown } from "../utils/markdown";
import type {
  ArchitectureZoom,
  ExplorerView,
  PolicyLabRefTab,
  PolicySimulatorId,
} from "../utils/urlState";

export interface OverviewNavigateOptions {
  zoom?: ArchitectureZoom;
  tourId?: string;
  traceId?: string;
  lab?: PolicyLabRefTab;
  policy?: PolicySimulatorId;
}

interface OverviewViewProps {
  data: ExplorerData;
  onNavigate: (view: ExplorerView, options?: OverviewNavigateOptions) => void;
}

export function OverviewView({ data, onNavigate }: OverviewViewProps) {
  const { stats, domains, tours, traces } = data;

  const tourMetrics = useMemo(() => {
    let totalSteps = 0;
    let totalDeepDives = 0;
    let totalVerifiedAnchors = 0;
    for (const tour of tours) {
      totalSteps += tour.steps.length;
      for (const step of tour.steps) {
        totalVerifiedAnchors += step.code_refs.length + step.test_refs.length;
        totalDeepDives += step.deep_dives.length;
        for (const dd of step.deep_dives) {
          totalVerifiedAnchors += dd.code_refs.length + dd.test_refs.length;
        }
      }
    }
    return { totalSteps, totalDeepDives, totalVerifiedAnchors };
  }, [tours]);

  const traceMetrics = useMemo(() => {
    let totalRuns = 0;
    let totalEvents = 0;
    for (const trace of traces) {
      totalRuns += trace.runs.length;
      totalEvents += trace.events.length;
    }
    return { totalRuns, totalEvents };
  }, [traces]);

  const statCards = [
    {
      id: "modules",
      label: "核心源码模块",
      value: `${stats.total_modules}`,
      sub: `Python ${stats.python_modules} · Web ${stats.web_modules} · ${stats.total_edges} 条依赖边`,
      icon: Layers,
      pillClass: "fc-pill-accent",
    },
    {
      id: "loc",
      label: "Python + TypeScript LOC",
      value: stats.total_loc.toLocaleString(),
      sub: `Python ${stats.python_loc.toLocaleString()} · Web ${stats.web_loc.toLocaleString()} · ${stats.total_symbols} 符号`,
      icon: Code2,
      pillClass: "fc-pill-blue",
    },
    {
      id: "tours",
      label: "已验证双粒度实现链路",
      value: `${tours.length} 条`,
      sub: `${tourMetrics.totalSteps} 宏观步骤 · ${tourMetrics.totalDeepDives} 细节分支 · ${tourMetrics.totalVerifiedAnchors} 源码/测试锚点`,
      icon: Route,
      pillClass: "fc-pill-emerald",
    },
    {
      id: "traces",
      label: "真实控制面 Golden Traces",
      value: `${traces.length} 条`,
      sub: `${traceMetrics.totalRuns} 个真实 Run · ${traceMetrics.totalEvents} 条 WAL 事件 · ${stats.total_api_routes} GET API`,
      icon: Activity,
      pillClass: "fc-pill-amber",
    },
  ];

  return (
    <div
      className="mx-auto max-w-[1440px] space-y-5 px-4 py-5 sm:px-6"
      data-testid="overview-view"
    >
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
                零静态漂移 · 100% 本地只读观测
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
              实时抽取模块依赖图、AST 符号边界、双粒度特性实现链路、真实控制面运行轨迹与门控策略真值表。
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => onNavigate("architecture", { zoom: "panorama" })}
              className="fc-btn fc-btn-accent px-3.5 py-2 text-[12.5px]"
            >
              <Layers className="h-3.5 w-3.5" />
              <span>5 领域全景</span>
              <ArrowRight className="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              onClick={() => onNavigate("tours")}
              className="fc-btn px-3 py-2 text-[12.5px]"
            >
              <Route className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
              <span>实现链路 ({tours.length})</span>
            </button>
            <button
              type="button"
              onClick={() => onNavigate("traces")}
              className="fc-btn px-3 py-2 text-[12.5px]"
            >
              <Activity className="h-3.5 w-3.5 text-[var(--fc-amber)]" />
              <span>轨迹回放 ({traces.length})</span>
            </button>
            <button
              type="button"
              onClick={() => onNavigate("contracts")}
              className="fc-btn px-3 py-2 text-[12.5px]"
            >
              <FileText className="h-3.5 w-3.5 text-[var(--fc-blue)]" />
              <span>契约与门控</span>
            </button>
          </div>
        </div>

        {/* Live telemetry strip */}
        <div
          className="mt-5 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4"
          data-testid="overview-telemetry-strip"
        >
          {statCards.map((card) => {
            const Icon = card.icon;
            return (
              <div
                key={card.id}
                data-testid={`overview-metric-${card.id}`}
                className="fc-panel-muted flex items-start justify-between gap-3 p-3.5"
              >
                <div className="min-w-0 space-y-1">
                  <div className="text-[11.5px] font-medium text-[var(--fc-text-muted)]">
                    {card.label}
                  </div>
                  <div className="fc-mono text-xl font-semibold tracking-tight text-[var(--fc-text)]">
                    {card.value}
                  </div>
                  <div className="fc-mono text-[11px] leading-snug text-[var(--fc-text-secondary)]">
                    {card.sub}
                  </div>
                </div>
                <span className={`fc-pill ${card.pillClass} shrink-0 p-1.5`}>
                  <Icon className="h-3.5 w-3.5" />
                </span>
              </div>
            );
          })}
        </div>
      </section>

      {/* Curated Quick-Entry Cards: Tours + Traces */}
      <div className="grid grid-cols-1 gap-5 xl:grid-cols-12">
        {/* 6 Dual-Granularity Implementation Tours */}
        <section
          className="fc-panel p-4 sm:p-5 xl:col-span-7"
          data-testid="overview-tours-grid"
        >
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2 border-b border-[var(--fc-border)] pb-2.5">
            <div className="flex items-center gap-2">
              <Route className="h-4 w-4 text-[var(--fc-emerald)]" />
              <h2 className="m-0 text-[13.5px] font-semibold text-[var(--fc-text)]">
                双粒度核心实现链路速达 ({tours.length})
              </h2>
            </div>
            <button
              type="button"
              onClick={() => onNavigate("tours")}
              className="fc-btn px-2.5 py-1 text-[11px]"
            >
              <span>打开剧场</span>
              <ArrowRight className="h-3 w-3" />
            </button>
          </div>
          {tours.length === 0 ? (
            <div className="py-6 text-center text-[12px] text-[var(--fc-text-muted)]">
              当前尚未抽取到实现链路导览。
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              {tours.map((tour) => {
                const deepDiveCount = tour.steps.reduce(
                  (sum, s) => sum + s.deep_dives.length,
                  0,
                );
                return (
                  <button
                    key={tour.id}
                    type="button"
                    data-testid={`overview-tour-card-${tour.id}`}
                    onClick={() => onNavigate("tours", { tourId: tour.id })}
                    className="fc-card fc-card-interactive flex flex-col justify-between p-3 text-left"
                  >
                    <div>
                      <div className="flex items-center justify-between gap-2">
                        <span className="fc-pill fc-pill-accent fc-mono text-[10px]">
                          #{tour.order} · {tour.category}
                        </span>
                        <span className="inline-flex items-center gap-1 text-[10.5px] text-[var(--fc-text-muted)]">
                          <Clock className="h-3 w-3" />
                          {tour.estimated_minutes}m
                        </span>
                      </div>
                      <div className="mt-1.5 text-[12.5px] font-semibold leading-snug text-[var(--fc-text)]">
                        {tour.title}
                      </div>
                      <div className="mt-1 line-clamp-2 text-[11px] text-[var(--fc-text-secondary)]">
                        {tour.subtitle}
                      </div>
                    </div>
                    <div className="mt-2.5 flex flex-wrap items-center justify-between gap-1.5 border-t border-[var(--fc-border)]/70 pt-2 text-[10.5px]">
                      <span className="fc-mono text-[var(--fc-text-muted)]">
                        {tour.steps.length} 步 · {deepDiveCount} 细节分支
                      </span>
                      <span className="inline-flex items-center gap-0.5 font-medium text-[var(--fc-accent)]">
                        进入导览 <ArrowRight className="h-3 w-3" />
                      </span>
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </section>

        {/* 4 Real Recorded Golden Traces */}
        <section
          className="fc-panel p-4 sm:p-5 xl:col-span-5"
          data-testid="overview-traces-grid"
        >
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2 border-b border-[var(--fc-border)] pb-2.5">
            <div className="flex items-center gap-2">
              <Activity className="h-4 w-4 text-[var(--fc-amber)]" />
              <h2 className="m-0 text-[13.5px] font-semibold text-[var(--fc-text)]">
                真实控制面 Golden Traces ({traces.length})
              </h2>
            </div>
            <button
              type="button"
              onClick={() => onNavigate("traces")}
              className="fc-btn px-2.5 py-1 text-[11px]"
            >
              <span>进入回放器</span>
              <ArrowRight className="h-3 w-3" />
            </button>
          </div>
          <div className="space-y-2.5">
            {traces.map((trace) => {
              const gateCount = trace.spec_gates.filter(
                (g) => g.active_gate !== null,
              ).length;
              return (
                <button
                  key={trace.id}
                  type="button"
                  data-testid={`overview-trace-card-${trace.id}`}
                  onClick={() => onNavigate("traces", { traceId: trace.id })}
                  className="fc-card fc-card-interactive block w-full p-3 text-left"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="text-[12.5px] font-semibold leading-snug text-[var(--fc-text)]">
                      {trace.title_zh}
                    </div>
                    <span className="fc-pill fc-pill-amber fc-mono shrink-0 text-[10px]">
                      {trace.total_duration_ms}ms
                    </span>
                  </div>
                  <div className="mt-1 line-clamp-2 text-[11px] text-[var(--fc-text-secondary)]">
                    {trace.scenario_summary_zh}
                  </div>
                  <div className="mt-2 flex flex-wrap items-center gap-1.5">
                    <span className="fc-pill fc-pill-neutral fc-mono text-[10px]">
                      {trace.runs.length} Run
                    </span>
                    <span className="fc-pill fc-pill-neutral fc-mono text-[10px]">
                      {trace.timeline_steps.length} 步骤
                    </span>
                    <span className="fc-pill fc-pill-neutral fc-mono text-[10px]">
                      {trace.events.length} WAL 事件
                    </span>
                    {trace.review_findings.length > 0 ? (
                      <span className="fc-pill fc-pill-blue fc-mono text-[10px]">
                        {trace.review_findings.length} 审查发现
                      </span>
                    ) : null}
                    {gateCount > 0 ? (
                      <span className="fc-pill fc-pill-rose fc-mono text-[10px]">
                        {gateCount} 人工门控
                      </span>
                    ) : null}
                  </div>
                </button>
              );
            })}
          </div>
        </section>
      </div>

      {/* Main content grid: Overview Markdown + 5 C4 Domains & Lab Quick Links */}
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
          <div
            className="fc-panel p-4"
            data-testid="overview-domains-panel"
          >
            <div className="mb-3 flex items-center justify-between">
              <h2 className="m-0 text-[13px] font-semibold text-[var(--fc-text)]">
                五大 C4 架构领域速览
              </h2>
              <button
                type="button"
                onClick={() => onNavigate("architecture", { zoom: "graph" })}
                className="fc-btn px-2 py-1 text-[11px]"
              >
                <GitBranch className="h-3 w-3" />
                <span>依赖图</span>
              </button>
            </div>
            <div className="space-y-2">
              {domains.map((dom) => {
                const style = getDomainStyle(dom.id);
                return (
                  <button
                    key={dom.id}
                    type="button"
                    data-testid={`overview-domain-card-${dom.id}`}
                    onClick={() =>
                      onNavigate("architecture", { zoom: "panorama" })
                    }
                    className="fc-card fc-card-interactive block w-full p-3 text-left"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[12.5px] font-semibold text-[var(--fc-text)]">
                        {dom.order}. {dom.name_zh}
                      </span>
                      <span className={`fc-pill fc-mono text-[10px] ${style.pillClass}`}>
                        {dom.module_count} 模块 · {dom.total_loc.toLocaleString()} LOC
                      </span>
                    </div>
                    <div className="mt-1 text-[11px] text-[var(--fc-text-secondary)]">
                      {dom.subtitle_zh}
                    </div>
                  </button>
                );
              })}
            </div>
          </div>

          <div className="fc-panel p-4">
            <div className="mb-3 flex items-center justify-between">
              <div className="flex items-center gap-1.5">
                <Sparkles className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
                <h2 className="m-0 text-[13px] font-semibold text-[var(--fc-text)]">
                  契约真值表与交互式门控实验台
                </h2>
              </div>
              <button
                type="button"
                onClick={() => onNavigate("contracts")}
                className="fc-btn px-2 py-1 text-[11px]"
              >
                打开实验台
              </button>
            </div>
            <div className="space-y-2 text-[12px] text-[var(--fc-text-secondary)]">
              <div className="flex items-center justify-between">
                <span>Pydantic 领域模型与枚举</span>
                <span className="fc-pill fc-pill-blue fc-mono">
                  {stats.total_models} / {stats.total_enums}
                </span>
              </div>
              <div className="flex items-center justify-between">
                <span>Typer CLI 子命令</span>
                <span className="fc-pill fc-pill-accent fc-mono">
                  {stats.total_cli_commands} 条
                </span>
              </div>
              <div className="flex items-center justify-between">
                <span>100% 只读 /api/* 路由</span>
                <span className="fc-pill fc-pill-emerald fc-mono">
                  {stats.total_api_routes} GET
                </span>
              </div>
            </div>
            <div className="mt-3 grid grid-cols-2 gap-1.5">
              {(
                [
                  { id: "gates", label: "四道门控推演" },
                  { id: "poc", label: "PoC 裁决矩阵" },
                  { id: "epistemic", label: "认识论隔离墙" },
                  { id: "concurrency", label: "并发与合入队列" },
                ] as const
              ).map((sim) => (
                <button
                  key={sim.id}
                  type="button"
                  onClick={() => onNavigate("contracts", { policy: sim.id })}
                  className="fc-btn justify-between px-2.5 py-1.5 text-[11px]"
                >
                  <span>{sim.label}</span>
                  <ArrowRight className="h-3 w-3 text-[var(--fc-accent)]" />
                </button>
              ))}
            </div>
          </div>
        </aside>
      </div>
    </div>
  );
}
