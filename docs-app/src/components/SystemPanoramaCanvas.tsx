import { ArrowRight, Compass, Layers, Sparkles } from "lucide-react";
import { useId, useMemo } from "react";
import type { ModuleItem, TourDocument } from "../types/explorer";
import type { PanoramaLoopId } from "../utils/urlState";

export type PanoramaZoneId =
  | "specs"
  | "cli"
  | "native-pr"
  | "daemon"
  | "scheduler"
  | "engine"
  | "gates"
  | "sandbox"
  | "runners"
  | "hosts"
  | "fc-state"
  | "lessons"
  | "review"
  | "fastapi"
  | "web-console"
  | "harness"
  | "store";

type FlowArteryId =
  | "specs-to-engine"
  | "cli-to-daemon"
  | "daemon-to-scheduler"
  | "scheduler-to-engine"
  | "engine-to-sandbox"
  | "sandbox-to-runners"
  | "sandbox-to-hosts"
  | "hosts-to-pr"
  | "engine-to-fc-state"
  | "lessons-to-coding"
  | "lessons-blocked-review"
  | "engine-to-review"
  | "review-to-engine"
  | "engine-to-store"
  | "daemon-to-store"
  | "store-to-fastapi"
  | "fastapi-to-web"
  | "store-to-harness"
  | "harness-to-lessons";

export interface PanoramaLoopSpec {
  id: PanoramaLoopId;
  pillLabel: string;
  tourId: string;
  tourOrder: number;
  summary: string;
  accentVar: string;
  zones: PanoramaZoneId[];
  flows: FlowArteryId[];
}

export const PANORAMA_LOOPS: PanoramaLoopSpec[] = [
  {
    id: "",
    pillLabel: "全量视图",
    tourId: "",
    tourOrder: 0,
    summary:
      "左进右出全链路全景：单一写入口 → 确定性控制面 → 隔离沙箱 → 认识论隔离墙 → 三层收敛审查 → 只读观测与 SQLite WAL 底座。",
    accentVar: "var(--fc-accent)",
    zones: [],
    flows: [],
  },
  {
    id: "loop-1",
    pillLabel: "① 单 Spec 闭环",
    tourId: "tour-01-lifecycle",
    tourOrder: 1,
    summary:
      "specs/active/*/spec.md → CLI/Daemon → WorkflowEngine → GitWorktreeSandbox 编码与路径守卫 → 零经验审查 → 四道门控与 PR 合入归档。",
    accentVar: "var(--fc-accent)",
    zones: [
      "specs",
      "cli",
      "native-pr",
      "engine",
      "gates",
      "sandbox",
      "runners",
      "hosts",
      "lessons",
      "review",
      "store",
    ],
    flows: [
      "specs-to-engine",
      "engine-to-sandbox",
      "sandbox-to-runners",
      "sandbox-to-hosts",
      "hosts-to-pr",
      "lessons-to-coding",
      "lessons-blocked-review",
      "engine-to-review",
      "review-to-engine",
      "engine-to-store",
    ],
  },
  {
    id: "loop-2",
    pillLabel: "② 三层审查 + PoC",
    tourId: "tour-02-review-poc",
    tourOrder: 2,
    summary:
      "Diff 穿越认识论隔离墙（0 Lessons -> Review）进入 Sharded Round-0 → Skeptic 反方证伪 → Ephemeral PoC 沙箱（无复现，不阻塞）→ 自动修复收敛。",
    accentVar: "var(--fc-rose)",
    zones: ["engine", "gates", "sandbox", "lessons", "review", "store"],
    flows: [
      "lessons-to-coding",
      "lessons-blocked-review",
      "engine-to-review",
      "review-to-engine",
      "engine-to-sandbox",
      "engine-to-store",
    ],
  },
  {
    id: "loop-3",
    pillLabel: "③ 并发与 Merge Queue",
    tourId: "tour-03-concurrency",
    tourOrder: 3,
    summary:
      "WorkspaceDaemon + ConcurrentScheduler（ProcessFileLock + 路径重叠排他）并行驱动多 Worktree，按 target_branch 串行化 Merge Queue 防止陈旧合入。",
    accentVar: "var(--fc-blue)",
    zones: ["cli", "daemon", "scheduler", "engine", "sandbox", "hosts", "store"],
    flows: [
      "cli-to-daemon",
      "daemon-to-scheduler",
      "scheduler-to-engine",
      "engine-to-sandbox",
      "sandbox-to-hosts",
      "daemon-to-store",
      "engine-to-store",
    ],
  },
  {
    id: "loop-4",
    pillLabel: "④ 多项目 fc/state",
    tourId: "tour-04-multi-project-handoff",
    tourOrder: 4,
    summary:
      "外部控制面 Workspace 统一纳管多目标仓库，通过 GitStateChannel（fc/state）与 GitHostAdapters 完成跨平台离线交接与双循环分阶段协作。",
    accentVar: "var(--fc-amber)",
    zones: [
      "specs",
      "cli",
      "native-pr",
      "daemon",
      "engine",
      "hosts",
      "fc-state",
      "store",
    ],
    flows: [
      "specs-to-engine",
      "cli-to-daemon",
      "daemon-to-scheduler",
      "scheduler-to-engine",
      "engine-to-fc-state",
      "sandbox-to-hosts",
      "hosts-to-pr",
      "daemon-to-store",
    ],
  },
  {
    id: "loop-5",
    pillLabel: "⑤ 集成分支 Promotion",
    tourId: "tour-05-promotion-stacks",
    tourOrder: 5,
    summary:
      "多 Spec 借助 target_branch 与 depends_on 组合集成分支栈，经确定性边界校验、合并队列收敛与 PR 审批后整体 Promotion 提升至受保护主分支。",
    accentVar: "var(--fc-violet)",
    zones: ["specs", "native-pr", "scheduler", "engine", "gates", "hosts", "store"],
    flows: [
      "specs-to-engine",
      "scheduler-to-engine",
      "engine-to-sandbox",
      "sandbox-to-hosts",
      "hosts-to-pr",
      "engine-to-store",
    ],
  },
  {
    id: "loop-6",
    pillLabel: "⑥ 只读 SSE + Harness + Orca",
    tourId: "tour-06-console-harness-orca",
    tourOrder: 6,
    summary:
      "SQLite WAL 单调事件流单向推送至 100% 只读 FastAPI /api/* + SSE /api/events 与三视图 Web 控制台；Harness 产出只读改进建议，可选接入 Orca ADE。",
    accentVar: "var(--fc-emerald)",
    zones: [
      "runners",
      "lessons",
      "fastapi",
      "web-console",
      "harness",
      "store",
    ],
    flows: [
      "store-to-fastapi",
      "fastapi-to-web",
      "store-to-harness",
      "harness-to-lessons",
      "lessons-to-coding",
      "lessons-blocked-review",
    ],
  },
];

interface ZoneBinding {
  modulePath: string;
  domainId: string;
  title: string;
}

const ZONE_BINDINGS: Record<PanoramaZoneId, ZoneBinding> = {
  specs: {
    modulePath: "forgecruise/specs.py",
    domainId: "domain-surface",
    title: "Spec 契约解析",
  },
  cli: {
    modulePath: "forgecruise/cli/main.py",
    domainId: "domain-surface",
    title: "forgecruise CLI 写入口",
  },
  "native-pr": {
    modulePath: "forgecruise/hosts/github.py",
    domainId: "domain-sandbox-adapters",
    title: "原生 GitHub/GitLab/Bitbucket PR",
  },
  daemon: {
    modulePath: "forgecruise/workspace_daemon.py",
    domainId: "domain-control-plane",
    title: "WorkspaceDaemon 多项目守护进程",
  },
  scheduler: {
    modulePath: "forgecruise/scheduler.py",
    domainId: "domain-control-plane",
    title: "ConcurrentScheduler 并发调度器",
  },
  engine: {
    modulePath: "forgecruise/engine.py",
    domainId: "domain-control-plane",
    title: "WorkflowEngine 双状态机与合并队列",
  },
  gates: {
    modulePath: "forgecruise/engine.py",
    domainId: "domain-control-plane",
    title: "四道高杠杆人工门控（Needs You）",
  },
  sandbox: {
    modulePath: "forgecruise/workspace.py",
    domainId: "domain-sandbox-adapters",
    title: "GitWorktreeSandbox 隔离沙箱与路径守卫",
  },
  runners: {
    modulePath: "forgecruise/runners/codex.py",
    domainId: "domain-sandbox-adapters",
    title: "AgentRunners (Codex/Antigravity/Orca/Mock)",
  },
  hosts: {
    modulePath: "forgecruise/hosts/github.py",
    domainId: "domain-sandbox-adapters",
    title: "GitHostAdapters 多托管适配",
  },
  "fc-state": {
    modulePath: "forgecruise/handoff.py",
    domainId: "domain-control-plane",
    title: "GitStateChannel (fc/state)",
  },
  lessons: {
    modulePath: "forgecruise/harness/lessons.py",
    domainId: "domain-review-isolation",
    title: "LessonInjector 经验注入与认识论隔离墙",
  },
  review: {
    modulePath: "forgecruise/review.py",
    domainId: "domain-review-isolation",
    title: "三层收敛审查与 PoC 临时沙箱",
  },
  fastapi: {
    modulePath: "forgecruise/api/app.py",
    domainId: "domain-observability-harness",
    title: "FastAPI 只读 API 与 SSE 广播",
  },
  "web-console": {
    modulePath: "web/src/App.tsx",
    domainId: "domain-observability-harness",
    title: "三视图只读工程控制台",
  },
  harness: {
    modulePath: "forgecruise/harness/diagnostics.py",
    domainId: "domain-observability-harness",
    title: "Harness 只读诊断顾问",
  },
  store: {
    modulePath: "forgecruise/store.py",
    domainId: "domain-control-plane",
    title: "SQLite WAL RuntimeStore & Event Broker",
  },
};

export interface SystemPanoramaCanvasProps {
  mode: "compact" | "full";
  modules?: ModuleItem[];
  tours?: TourDocument[];
  activeLoop: PanoramaLoopId;
  selectedModulePath?: string;
  onLoopChange: (loop: PanoramaLoopId) => void;
  onSelectSubsystem: (modulePath: string, domainId: string) => void;
  onJumpToTour?: (tourId: string) => void;
  onOpenArchitecture?: () => void;
}

export function SystemPanoramaCanvas({
  mode,
  modules = [],
  tours = [],
  activeLoop,
  selectedModulePath = "",
  onLoopChange,
  onSelectSubsystem,
  onJumpToTour,
  onOpenArchitecture,
}: SystemPanoramaCanvasProps) {
  const uid = useId().replace(/:/g, "");

  const modulePathSet = useMemo(
    () => new Set(modules.map((m) => m.path)),
    [modules],
  );

  const activeLoopSpec = useMemo(
    () =>
      PANORAMA_LOOPS.find((l) => l.id === activeLoop) ?? PANORAMA_LOOPS[0],
    [activeLoop],
  );

  const isLoopFiltered = activeLoopSpec.id !== "";
  const activeZoneSet = useMemo(
    () => new Set<PanoramaZoneId>(activeLoopSpec.zones),
    [activeLoopSpec],
  );
  const activeFlowSet = useMemo(
    () => new Set<FlowArteryId>(activeLoopSpec.flows),
    [activeLoopSpec],
  );

  const resolvedTourForLoop = useMemo(() => {
    if (!activeLoopSpec.id || tours.length === 0) return null;
    return (
      tours.find((t) => t.id === activeLoopSpec.tourId) ??
      tours.find((t) => t.order === activeLoopSpec.tourOrder) ??
      tours[0] ??
      null
    );
  }, [activeLoopSpec, tours]);

  const resolveBindingModule = (zoneId: PanoramaZoneId): string => {
    const binding = ZONE_BINDINGS[zoneId];
    if (modules.length === 0 || modulePathSet.has(binding.modulePath)) {
      return binding.modulePath;
    }
    const domainFallback = modules.find((m) => m.domain === binding.domainId);
    return domainFallback?.path ?? binding.modulePath;
  };

  const handleActivateZone = (zoneId: PanoramaZoneId) => {
    const binding = ZONE_BINDINGS[zoneId];
    const targetModule = resolveBindingModule(zoneId);
    onSelectSubsystem(targetModule, binding.domainId);
  };

  const handleZoneKeyDown = (
    event: React.KeyboardEvent<SVGGElement>,
    zoneId: PanoramaZoneId,
  ) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      handleActivateZone(zoneId);
    }
  };

  const zoneOpacity = (zoneId: PanoramaZoneId): number => {
    if (!isLoopFiltered) return 1;
    return activeZoneSet.has(zoneId) ? 1 : 0.35;
  };

  const isZoneHighlighted = (zoneId: PanoramaZoneId): boolean => {
    const binding = ZONE_BINDINGS[zoneId];
    if (
      selectedModulePath &&
      (selectedModulePath === binding.modulePath ||
        selectedModulePath === resolveBindingModule(zoneId))
    ) {
      return true;
    }
    return isLoopFiltered && activeZoneSet.has(zoneId);
  };

  const flowStyle = (
    flowId: FlowArteryId,
    defaultColor: string,
    alwaysAnimated = false,
  ) => {
    const active = isLoopFiltered && activeFlowSet.has(flowId);
    const dimmed = isLoopFiltered && !active;
    return {
      stroke: active ? activeLoopSpec.accentVar : defaultColor,
      strokeWidth: active ? 2.6 : 1.6,
      opacity: dimmed ? 0.16 : active ? 1 : 0.78,
      className: active
        ? "fc-flow-animated"
        : alwaysAnimated && !dimmed
          ? "fc-flow-animated-slow"
          : undefined,
    };
  };

  const zoneProps = (zoneId: PanoramaZoneId, ariaLabel: string) => ({
    role: "button" as const,
    tabIndex: 0,
    "aria-label": ariaLabel,
    "data-testid": `panorama-zone-${zoneId}`,
    "data-loop-active":
      isLoopFiltered && activeZoneSet.has(zoneId) ? "true" : "false",
    className: "fc-panorama-zone",
    style: { opacity: zoneOpacity(zoneId) },
    onClick: () => handleActivateZone(zoneId),
    onKeyDown: (e: React.KeyboardEvent<SVGGElement>) =>
      handleZoneKeyDown(e, zoneId),
  });

  const markerAccent = `url(#${uid}-arrow-accent)`;
  const markerBlue = `url(#${uid}-arrow-blue)`;
  const markerAmber = `url(#${uid}-arrow-amber)`;
  const markerEmerald = `url(#${uid}-arrow-emerald)`;
  const markerRose = `url(#${uid}-arrow-rose)`;

  const isCompact = mode === "compact";

  return (
    <section
      className="fc-panel overflow-hidden"
      data-testid="system-panorama-canvas"
      data-mode={mode}
      data-active-loop={activeLoop || "all"}
    >
      {/* Top Loop Highlight Control Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3.5 py-2.5">
        <div className="flex flex-wrap items-center gap-2">
          <span className="inline-flex items-center gap-1.5 text-[12px] font-semibold text-[var(--fc-text)]">
            <Compass className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
            <span>系统空间全景与核心闭环光路</span>
          </span>
          <span className="hidden text-[11px] text-[var(--fc-text-muted)] xl:inline">
            点击核心链路点亮流向 · 点击任意子系统直达 L3 源码抽屉
          </span>
        </div>

        {isCompact && onOpenArchitecture ? (
          <button
            type="button"
            onClick={onOpenArchitecture}
            className="fc-btn px-2.5 py-1 text-[11px]"
          >
            <Layers className="h-3 w-3 text-[var(--fc-accent)]" />
            <span>展开 L1/L2 架构图谱</span>
            <ArrowRight className="h-3 w-3" />
          </button>
        ) : null}
      </div>

      {/* 7 Interactive Loop Pills (All + 6 Core Loops) */}
      <div
        className="flex flex-wrap items-center gap-1.5 border-b border-[var(--fc-border)] bg-[var(--fc-surface)] px-3.5 py-2"
        role="group"
        aria-label="核心闭环光路高亮切换"
        data-testid="panorama-loop-bar"
      >
        {PANORAMA_LOOPS.map((loop) => {
          const isSelected = activeLoopSpec.id === loop.id;
          return (
            <button
              key={loop.id || "all"}
              type="button"
              aria-pressed={isSelected}
              data-testid={`panorama-loop-pill-${loop.id || "all"}`}
              onClick={() => onLoopChange(loop.id)}
              className={`inline-flex cursor-pointer items-center gap-1 rounded-full border px-2.5 py-1 text-[11px] font-medium transition-all ${
                isSelected
                  ? "border-[var(--fc-accent)] bg-[var(--fc-accent-bg)] text-[var(--fc-accent)] shadow-xs"
                  : "border-[var(--fc-border)] bg-[var(--fc-surface-muted)] text-[var(--fc-text-secondary)] hover:border-[var(--fc-border-strong)] hover:text-[var(--fc-text)]"
              }`}
            >
              {loop.id === "" ? (
                <Sparkles className="h-3 w-3 shrink-0" />
              ) : null}
              <span>{loop.pillLabel}</span>
            </button>
          );
        })}
      </div>

      {/* 1-Line Active Loop Summary + 1-Click Tour CTA */}
      <div
        data-testid="panorama-loop-summary"
        className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--fc-border)]/70 bg-[var(--fc-surface-muted)]/60 px-3.5 py-1.5 text-[11.5px]"
      >
        <div className="flex min-w-0 items-center gap-2 text-[var(--fc-text-secondary)]">
          <span
            className="h-2 w-2 shrink-0 rounded-full"
            style={{ backgroundColor: activeLoopSpec.accentVar }}
          />
          <span className="truncate font-medium text-[var(--fc-text)]">
            {activeLoopSpec.pillLabel}：
          </span>
          <span className="truncate">{activeLoopSpec.summary}</span>
        </div>

        {resolvedTourForLoop && onJumpToTour ? (
          <button
            type="button"
            data-testid="panorama-jump-tour-cta"
            onClick={() => onJumpToTour(resolvedTourForLoop.id)}
            className="fc-btn fc-btn-accent shrink-0 px-2.5 py-1 text-[11px]"
          >
            <span>进入逐步源码拆解</span>
            <ArrowRight className="h-3 w-3" />
          </button>
        ) : null}
      </div>

      {/* Interactive Spatial Vector Architecture SVG */}
      <div
        className={`w-full overflow-x-auto bg-[var(--fc-surface-recessed)] ${
          isCompact ? "px-2.5 py-2" : "px-3.5 py-3"
        }`}
      >
        <svg
          viewBox="0 0 1200 584"
          role="img"
          aria-label="ForgeCruise 空间系统架构全景图"
          className={`mx-auto block w-full min-w-[820px] select-none ${
            isCompact ? "max-h-[430px]" : "max-h-[560px]"
          }`}
          style={{ height: "auto" }}
        >
          <defs>
            <marker
              id={`${uid}-arrow-accent`}
              viewBox="0 0 10 10"
              refX="8.5"
              refY="5"
              markerWidth="6.5"
              markerHeight="6.5"
              orient="auto-start-reverse"
            >
              <path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="var(--fc-accent)" />
            </marker>
            <marker
              id={`${uid}-arrow-blue`}
              viewBox="0 0 10 10"
              refX="8.5"
              refY="5"
              markerWidth="6.5"
              markerHeight="6.5"
              orient="auto-start-reverse"
            >
              <path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="var(--fc-blue)" />
            </marker>
            <marker
              id={`${uid}-arrow-amber`}
              viewBox="0 0 10 10"
              refX="8.5"
              refY="5"
              markerWidth="6.5"
              markerHeight="6.5"
              orient="auto-start-reverse"
            >
              <path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="var(--fc-amber)" />
            </marker>
            <marker
              id={`${uid}-arrow-emerald`}
              viewBox="0 0 10 10"
              refX="8.5"
              refY="5"
              markerWidth="6.5"
              markerHeight="6.5"
              orient="auto-start-reverse"
            >
              <path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="var(--fc-emerald)" />
            </marker>
            <marker
              id={`${uid}-arrow-rose`}
              viewBox="0 0 10 10"
              refX="8.5"
              refY="5"
              markerWidth="6.5"
              markerHeight="6.5"
              orient="auto-start-reverse"
            >
              <path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="var(--fc-rose)" />
            </marker>

            {/* Subtle diagonal hatch for Epistemic Firewall */}
            <pattern
              id={`${uid}-firewall-hatch`}
              width="8"
              height="8"
              patternUnits="userSpaceOnUse"
              patternTransform="rotate(45)"
            >
              <line
                x1="0"
                y1="0"
                x2="0"
                y2="8"
                stroke="var(--fc-emerald)"
                strokeOpacity="0.22"
                strokeWidth="2"
              />
            </pattern>
          </defs>

          {/* ============================================================== */}
          {/* LAYER 1: ARCHITECTURAL ENCLOSURE BOUNDARIES                    */}
          {/* ============================================================== */}

          {/* Left Column: Single Mutation Surface */}
          <rect
            x="16"
            y="16"
            width="216"
            height="438"
            rx="12"
            fill="var(--fc-blue-bg)"
            fillOpacity="0.42"
            stroke="var(--fc-blue-border)"
            strokeWidth="1.4"
          />
          <text
            x="28"
            y="38"
            fill="var(--fc-blue)"
            fontSize="12"
            fontWeight="700"
          >
            Single Mutation Surface
          </text>
          <rect
            x="28"
            y="45"
            width="148"
            height="20"
            rx="10"
            fill="var(--fc-surface)"
            stroke="var(--fc-blue-border)"
            strokeWidth="1"
          />
          <text
            x="102"
            y="59"
            textAnchor="middle"
            fill="var(--fc-blue)"
            fontSize="10"
            fontWeight="600"
          >
            仅此写入口 · 零 Web 表单
          </text>

          {/* Center-Top: Deterministic Control Plane */}
          <rect
            x="252"
            y="16"
            width="422"
            height="212"
            rx="12"
            fill="var(--fc-accent-bg)"
            fillOpacity="0.34"
            stroke="var(--fc-accent-border)"
            strokeWidth="1.4"
          />
          <text
            x="266"
            y="38"
            fill="var(--fc-accent)"
            fontSize="12"
            fontWeight="700"
          >
            Deterministic Control Plane · 确定性编排控制面
          </text>
          <text
            x="662"
            y="38"
            textAnchor="end"
            fill="var(--fc-text-muted)"
            fontSize="10"
            className="fc-mono"
          >
            Domain 02
          </text>

          {/* Center-Bottom: Sandboxed Execution & Multi-Host Adapters */}
          <rect
            x="252"
            y="244"
            width="422"
            height="210"
            rx="12"
            fill="var(--fc-amber-bg)"
            fillOpacity="0.38"
            stroke="var(--fc-amber)"
            strokeWidth="1.6"
            strokeDasharray="6 4"
          />
          <text
            x="266"
            y="265"
            fill="var(--fc-amber)"
            fontSize="11.5"
            fontWeight="700"
          >
            GitWorktreeSandbox · -c core.hooksPath=/dev/null · Clean Env
          </text>
          <text
            x="662"
            y="265"
            textAnchor="end"
            fill="var(--fc-text-muted)"
            fontSize="10"
            className="fc-mono"
          >
            Domain 03
          </text>

          {/* Vertical Physical Partition: Epistemic Firewall */}
          <g data-testid="panorama-epistemic-firewall">
            <rect
              x="686"
              y="16"
              width="60"
              height="438"
              rx="10"
              fill={`url(#${uid}-firewall-hatch)`}
              stroke="var(--fc-emerald)"
              strokeWidth="1.8"
            />
            <rect
              x="690"
              y="22"
              width="52"
              height="226"
              rx="7"
              fill="var(--fc-surface)"
              fillOpacity="0.88"
              stroke="var(--fc-emerald-border)"
              strokeWidth="1"
            />
            <text
              x="716"
              y="135"
              textAnchor="middle"
              fill="var(--fc-emerald)"
              fontSize="10.5"
              fontWeight="700"
              transform="rotate(-90 716 135)"
            >
              Epistemic Firewall · 0 Lessons → Review
            </text>
          </g>

          {/* Right-Top: 3-Layer Convergent Review */}
          <rect
            x="760"
            y="16"
            width="424"
            height="212"
            rx="12"
            fill="var(--fc-rose-bg)"
            fillOpacity="0.38"
            stroke="var(--fc-rose-border)"
            strokeWidth="1.4"
          />
          <text
            x="774"
            y="38"
            fill="var(--fc-rose)"
            fontSize="12"
            fontWeight="700"
          >
            3-Layer Convergent Review · 独立收敛审查
          </text>
          <text
            x="1172"
            y="38"
            textAnchor="end"
            fill="var(--fc-text-muted)"
            fontSize="10"
            className="fc-mono"
          >
            0 Lessons Injected
          </text>

          {/* Right-Bottom: 100% Read-Only Observability & Harness */}
          <rect
            x="760"
            y="244"
            width="424"
            height="210"
            rx="12"
            fill="var(--fc-emerald-bg)"
            fillOpacity="0.36"
            stroke="var(--fc-emerald)"
            strokeWidth="1.5"
            strokeDasharray="5 3"
          />
          <text
            x="774"
            y="265"
            fill="var(--fc-emerald)"
            fontSize="11.5"
            fontWeight="700"
          >
            100% Read-Only Observability &amp; Harness
          </text>
          <text
            x="1172"
            y="265"
            textAnchor="end"
            fill="var(--fc-emerald)"
            fontSize="10"
            className="fc-mono"
          >
            GET /api/* + SSE /api/events
          </text>

          {/* ============================================================== */}
          {/* LAYER 2: DIRECTED FLOW ARTERIES                                */}
          {/* ============================================================== */}

          {/* specs -> engine */}
          <path
            d="M 218 118 L 264 118"
            fill="none"
            markerEnd={markerBlue}
            {...flowStyle("specs-to-engine", "var(--fc-blue)")}
          />

          {/* cli -> daemon */}
          <path
            d="M 218 228 L 238 228 L 238 106 L 264 106"
            fill="none"
            markerEnd={markerBlue}
            {...flowStyle("cli-to-daemon", "var(--fc-blue)")}
          />

          {/* daemon -> scheduler -> engine */}
          <path
            d="M 380 100 L 400 100"
            fill="none"
            markerEnd={markerAccent}
            {...flowStyle("daemon-to-scheduler", "var(--fc-accent)")}
          />
          <path
            d="M 526 100 L 546 100"
            fill="none"
            markerEnd={markerAccent}
            {...flowStyle("scheduler-to-engine", "var(--fc-accent)")}
          />

          {/* engine <-> sandbox */}
          <path
            d="M 588 156 L 588 238 L 352 238 L 352 276"
            fill="none"
            markerEnd={markerAmber}
            {...flowStyle("engine-to-sandbox", "var(--fc-amber)")}
          />

          {/* sandbox -> runners & hosts */}
          <path
            d="M 442 314 L 468 314"
            fill="none"
            markerEnd={markerAmber}
            {...flowStyle("sandbox-to-runners", "var(--fc-amber)")}
          />
          <path
            d="M 352 356 L 352 376"
            fill="none"
            markerEnd={markerAmber}
            {...flowStyle("sandbox-to-hosts", "var(--fc-amber)")}
          />

          {/* hosts <-> Native PR */}
          <path
            d="M 264 410 L 218 410"
            fill="none"
            markerEnd={markerBlue}
            {...flowStyle("hosts-to-pr", "var(--fc-blue)")}
          />

          {/* engine -> fc/state */}
          <path
            d="M 618 156 L 618 376"
            fill="none"
            markerEnd={markerAmber}
            {...flowStyle("engine-to-fc-state", "var(--fc-amber)")}
          />

          {/* engine -> review (Diff across firewall, NO lessons) */}
          <path
            d="M 662 84 L 774 84"
            fill="none"
            markerEnd={markerRose}
            {...flowStyle("engine-to-review", "var(--fc-rose)", true)}
          />
          <rect
            x="676"
            y="66"
            width="80"
            height="15"
            rx="4"
            fill="var(--fc-surface)"
            stroke="var(--fc-rose-border)"
            strokeWidth="0.9"
          />
          <text
            x="716"
            y="77"
            textAnchor="middle"
            fill="var(--fc-rose)"
            fontSize="9"
            fontWeight="600"
          >
            Diff + Spec
          </text>

          {/* review -> engine (verdict return) */}
          <path
            d="M 774 128 L 662 128"
            fill="none"
            markerEnd={markerAccent}
            {...flowStyle("review-to-engine", "var(--fc-accent)")}
          />
          <rect
            x="679"
            y="132"
            width="74"
            height="15"
            rx="4"
            fill="var(--fc-surface)"
            stroke="var(--fc-accent-border)"
            strokeWidth="0.9"
          />
          <text
            x="716"
            y="143"
            textAnchor="middle"
            fill="var(--fc-accent)"
            fontSize="9"
            fontWeight="600"
          >
            Verdict 裁决
          </text>

          {/* Epistemic Firewall ONE-WAY Green Arc: LessonInjector -> run_coding (LEFT) */}
          <path
            d="M 692 312 C 674 312, 668 232, 636 156"
            fill="none"
            markerEnd={markerEmerald}
            {...flowStyle("lessons-to-coding", "var(--fc-emerald)", true)}
          />
          <rect
            x="622"
            y="224"
            width="92"
            height="16"
            rx="4"
            fill="var(--fc-emerald-bg)"
            stroke="var(--fc-emerald)"
            strokeWidth="1"
          />
          <text
            x="668"
            y="235"
            textAnchor="middle"
            fill="var(--fc-emerald)"
            fontSize="9"
            fontWeight="700"
          >
            active → Coding
          </text>

          {/* EXPLICIT BLOCKED MARKER stopping lessons -> run_review (RIGHT) */}
          <g
            data-testid="panorama-lessons-blocked-marker"
            style={{
              opacity:
                isLoopFiltered && !activeFlowSet.has("lessons-blocked-review")
                  ? 0.35
                  : 1,
            }}
          >
            <path
              d="M 740 302 L 764 214"
              fill="none"
              stroke="var(--fc-rose)"
              strokeWidth="1.8"
              strokeDasharray="3 3"
            />
            <circle
              cx="756"
              cy="244"
              r="11"
              fill="var(--fc-rose-bg)"
              stroke="var(--fc-rose)"
              strokeWidth="1.8"
            />
            <text
              x="756"
              y="248"
              textAnchor="middle"
              fill="var(--fc-rose)"
              fontSize="12"
              fontWeight="800"
            >
              ✕
            </text>
          </g>

          {/* Store Backbone Vertical Conduits */}
          {/* daemon -> store */}
          <path
            d="M 322 152 L 322 230 L 244 230 L 244 484"
            fill="none"
            markerEnd={markerAccent}
            {...flowStyle("daemon-to-store", "var(--fc-accent)")}
          />
          {/* engine -> store */}
          <path
            d="M 564 156 L 564 484"
            fill="none"
            markerEnd={markerAccent}
            {...flowStyle("engine-to-store", "var(--fc-accent)")}
          />
          {/* store -> fastapi */}
          <path
            d="M 852 484 L 852 356"
            fill="none"
            markerEnd={markerEmerald}
            {...flowStyle("store-to-fastapi", "var(--fc-emerald)", true)}
          />
          {/* fastapi -> web console */}
          <path
            d="M 946 318 L 972 318"
            fill="none"
            markerEnd={markerEmerald}
            {...flowStyle("fastapi-to-web", "var(--fc-emerald)", true)}
          />
          {/* store -> harness */}
          <path
            d="M 992 484 L 992 438"
            fill="none"
            markerEnd={markerEmerald}
            {...flowStyle("store-to-harness", "var(--fc-emerald)")}
          />
          {/* harness -> lessons (candidate advisory) */}
          <path
            d="M 774 410 L 744 410"
            fill="none"
            strokeDasharray="4 3"
            markerEnd={markerEmerald}
            {...flowStyle("harness-to-lessons", "var(--fc-emerald)")}
          />

          {/* ============================================================== */}
          {/* LAYER 3: CLICKABLE SUBSYSTEM ZONES                             */}
          {/* ============================================================== */}

          {/* 1. Left Column Zones */}
          <g {...zoneProps("specs", "查看 Spec 契约解析模块 (forgecruise/specs.py)")}>
            <rect
              className="fc-zone-box"
              x="28"
              y="78"
              width="190"
              height="86"
              rx="9"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("specs")
                  ? "var(--fc-blue)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("specs") ? 2.2 : 1.2}
            />
            <rect
              x="28"
              y="78"
              width="4"
              height="86"
              rx="2"
              fill="var(--fc-blue)"
            />
            <text
              x="42"
              y="100"
              fill="var(--fc-text)"
              fontSize="11.5"
              fontWeight="700"
              className="fc-mono"
            >
              specs/active/*/spec.md
            </text>
            <text
              x="42"
              y="119"
              fill="var(--fc-text-secondary)"
              fontSize="10.5"
            >
              Markdown + YAML 契约声明
            </text>
            <text
              x="42"
              y="137"
              fill="var(--fc-text-muted)"
              fontSize="9.5"
              className="fc-mono"
            >
              allowed_paths · depends_on
            </text>
            <text
              x="42"
              y="153"
              fill="var(--fc-blue)"
              fontSize="9.5"
              className="fc-mono"
            >
              forgecruise/specs.py
            </text>
          </g>

          <g {...zoneProps("cli", "查看统一命令行入口 (forgecruise/cli/main.py)")}>
            <rect
              className="fc-zone-box"
              x="28"
              y="186"
              width="190"
              height="92"
              rx="9"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("cli")
                  ? "var(--fc-blue)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("cli") ? 2.2 : 1.2}
            />
            <rect
              x="28"
              y="186"
              width="4"
              height="92"
              rx="2"
              fill="var(--fc-blue)"
            />
            <text
              x="42"
              y="208"
              fill="var(--fc-text)"
              fontSize="12"
              fontWeight="700"
              className="fc-mono"
            >
              forgecruise CLI
            </text>
            <text
              x="42"
              y="227"
              fill="var(--fc-text-secondary)"
              fontSize="10.5"
            >
              Typer 子命令与人工审批写入口
            </text>
            <text
              x="42"
              y="246"
              fill="var(--fc-text-muted)"
              fontSize="9.5"
              className="fc-mono"
            >
              run · approve · resume · lessons
            </text>
            <text
              x="42"
              y="264"
              fill="var(--fc-blue)"
              fontSize="9.5"
              className="fc-mono"
            >
              forgecruise/cli/main.py
            </text>
          </g>

          <g
            {...zoneProps(
              "native-pr",
              "查看原生 GitHub/GitLab/Bitbucket PR 集成模块",
            )}
          >
            <rect
              className="fc-zone-box"
              x="28"
              y="300"
              width="190"
              height="136"
              rx="9"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("native-pr")
                  ? "var(--fc-blue)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("native-pr") ? 2.2 : 1.2}
            />
            <rect
              x="28"
              y="300"
              width="4"
              height="136"
              rx="2"
              fill="var(--fc-blue)"
            />
            <text
              x="42"
              y="323"
              fill="var(--fc-text)"
              fontSize="11.5"
              fontWeight="700"
            >
              Native GitHub / GitLab
            </text>
            <text
              x="42"
              y="340"
              fill="var(--fc-text)"
              fontSize="11.5"
              fontWeight="700"
            >
              / Bitbucket PR
            </text>
            <text
              x="42"
              y="362"
              fill="var(--fc-text-secondary)"
              fontSize="10.5"
            >
              1 Spec = 1 Worktree = 1 PR
            </text>
            <text
              x="42"
              y="381"
              fill="var(--fc-text-muted)"
              fontSize="10"
            >
              受保护分支人工 PR 审批门控
            </text>
            <text
              x="42"
              y="402"
              fill="var(--fc-text-muted)"
              fontSize="9.5"
              className="fc-mono"
            >
              main · master · release/*
            </text>
            <text
              x="42"
              y="422"
              fill="var(--fc-blue)"
              fontSize="9.5"
              className="fc-mono"
            >
              forgecruise/hosts/*.py
            </text>
          </g>

          {/* 2. Center-Top Zones: Deterministic Control Plane */}
          <g
            {...zoneProps(
              "daemon",
              "查看 WorkspaceDaemon 模块 (forgecruise/workspace_daemon.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="264"
              y="52"
              width="116"
              height="96"
              rx="8"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("daemon")
                  ? "var(--fc-accent)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("daemon") ? 2.2 : 1.2}
            />
            <text
              x="274"
              y="74"
              fill="var(--fc-text)"
              fontSize="11"
              fontWeight="700"
            >
              WorkspaceDaemon
            </text>
            <text
              x="274"
              y="93"
              fill="var(--fc-text-secondary)"
              fontSize="10"
            >
              多项目控制面守护
            </text>
            <text
              x="274"
              y="110"
              fill="var(--fc-text-muted)"
              fontSize="9.5"
            >
              事件监听与心跳调度
            </text>
            <text
              x="274"
              y="136"
              fill="var(--fc-accent)"
              fontSize="9"
              className="fc-mono"
            >
              workspace_daemon.py
            </text>
          </g>

          <g
            {...zoneProps(
              "scheduler",
              "查看 ConcurrentScheduler 模块 (forgecruise/scheduler.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="402"
              y="52"
              width="124"
              height="96"
              rx="8"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("scheduler")
                  ? "var(--fc-accent)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("scheduler") ? 2.2 : 1.2}
            />
            <text
              x="412"
              y="74"
              fill="var(--fc-text)"
              fontSize="11"
              fontWeight="700"
            >
              ConcurrentScheduler
            </text>
            <text
              x="412"
              y="93"
              fill="var(--fc-text-secondary)"
              fontSize="10"
            >
              ProcessFileLock 排他
            </text>
            <text
              x="412"
              y="110"
              fill="var(--fc-text-muted)"
              fontSize="9.5"
            >
              路径重叠与依赖门控
            </text>
            <text
              x="412"
              y="136"
              fill="var(--fc-accent)"
              fontSize="9"
              className="fc-mono"
            >
              scheduler.py
            </text>
          </g>

          <g
            {...zoneProps(
              "engine",
              "查看 WorkflowEngine 模块 (forgecruise/engine.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="548"
              y="52"
              width="114"
              height="104"
              rx="8"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("engine")
                  ? "var(--fc-accent)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("engine") ? 2.2 : 1.2}
            />
            <text
              x="558"
              y="73"
              fill="var(--fc-text)"
              fontSize="11"
              fontWeight="700"
            >
              WorkflowEngine
            </text>
            <text
              x="558"
              y="91"
              fill="var(--fc-text-secondary)"
              fontSize="9.5"
            >
              Dispatch / Converge
            </text>
            <text
              x="558"
              y="107"
              fill="var(--fc-text-secondary)"
              fontSize="9.5"
            >
              Per-Branch
            </text>
            <text
              x="558"
              y="121"
              fill="var(--fc-text-secondary)"
              fontSize="9.5"
            >
              Merge Queue
            </text>
            <text
              x="558"
              y="144"
              fill="var(--fc-accent)"
              fontSize="9"
              className="fc-mono"
            >
              engine.py
            </text>
          </g>

          {/* 4 Needs You Gate Indicators */}
          <g
            {...zoneProps(
              "gates",
              "查看四道高杠杆人工门控实现 (forgecruise/engine.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="264"
              y="164"
              width="398"
              height="54"
              rx="8"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("gates")
                  ? "var(--fc-rose)"
                  : "var(--fc-border)"
              }
              strokeWidth={isZoneHighlighted("gates") ? 2 : 1.1}
            />
            <text
              x="275"
              y="181"
              fill="var(--fc-rose)"
              fontSize="10"
              fontWeight="700"
            >
              4 High-Leverage Human Gates（Needs You 停机门控）
            </text>

            {[
              { x: 274, w: 92, label: "spec_review" },
              { x: 371, w: 94, label: "path_boundary" },
              { x: 470, w: 92, label: "circuit_breaker" },
              { x: 567, w: 86, label: "pr_approval" },
            ].map((gate) => (
              <g key={gate.label}>
                <rect
                  x={gate.x}
                  y="189"
                  width={gate.w}
                  height="21"
                  rx="10"
                  fill="var(--fc-rose-bg)"
                  stroke="var(--fc-rose-border)"
                  strokeWidth="1"
                />
                <text
                  x={gate.x + gate.w / 2}
                  y="203"
                  textAnchor="middle"
                  fill="var(--fc-rose)"
                  fontSize="9"
                  fontWeight="600"
                  className="fc-mono"
                >
                  {gate.label}
                </text>
              </g>
            ))}
          </g>

          {/* 3. Center-Bottom Zones: Sandboxed Execution & Multi-Host Adapters */}
          <g
            {...zoneProps(
              "sandbox",
              "查看 GitWorktreeSandbox 沙箱模块 (forgecruise/workspace.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="264"
              y="278"
              width="178"
              height="76"
              rx="8"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("sandbox")
                  ? "var(--fc-amber)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("sandbox") ? 2.2 : 1.2}
            />
            <text
              x="275"
              y="299"
              fill="var(--fc-text)"
              fontSize="11.5"
              fontWeight="700"
            >
              GitWorktreeSandbox
            </text>
            <text
              x="275"
              y="317"
              fill="var(--fc-text-secondary)"
              fontSize="10"
            >
              路径边界守卫 · 白名单环境
            </text>
            <text
              x="275"
              y="339"
              fill="var(--fc-amber)"
              fontSize="9.5"
              className="fc-mono"
            >
              forgecruise/workspace.py
            </text>
          </g>

          <g
            {...zoneProps(
              "runners",
              "查看 AgentRunners 执行器适配 (forgecruise/runners/codex.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="470"
              y="278"
              width="192"
              height="76"
              rx="8"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("runners")
                  ? "var(--fc-amber)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("runners") ? 2.2 : 1.2}
            />
            <text
              x="481"
              y="299"
              fill="var(--fc-text)"
              fontSize="11.5"
              fontWeight="700"
            >
              AgentRunners
            </text>
            <text
              x="481"
              y="317"
              fill="var(--fc-text-secondary)"
              fontSize="10"
            >
              Codex · Antigravity · Orca · Mock
            </text>
            <text
              x="481"
              y="339"
              fill="var(--fc-amber)"
              fontSize="9.5"
              className="fc-mono"
            >
              runners/*.py + ade/orca.py
            </text>
          </g>

          <g
            {...zoneProps(
              "hosts",
              "查看 GitHostAdapters 多托管适配 (forgecruise/hosts/github.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="264"
              y="376"
              width="198"
              height="66"
              rx="8"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("hosts")
                  ? "var(--fc-amber)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("hosts") ? 2.2 : 1.2}
            />
            <text
              x="275"
              y="397"
              fill="var(--fc-text)"
              fontSize="11"
              fontWeight="700"
            >
              GitHostAdapters
            </text>
            <text
              x="275"
              y="414"
              fill="var(--fc-text-secondary)"
              fontSize="9.5"
            >
              Local · GitHub · GitLab · Bitbucket
            </text>
            <text
              x="275"
              y="431"
              fill="var(--fc-amber)"
              fontSize="9"
              className="fc-mono"
            >
              forgecruise/hosts/*.py
            </text>
          </g>

          <g
            {...zoneProps(
              "fc-state",
              "查看 GitStateChannel (fc/state) 跨平台交接模块 (forgecruise/handoff.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="474"
              y="376"
              width="188"
              height="66"
              rx="8"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("fc-state")
                  ? "var(--fc-amber)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("fc-state") ? 2.2 : 1.2}
            />
            <text
              x="485"
              y="397"
              fill="var(--fc-text)"
              fontSize="11"
              fontWeight="700"
            >
              GitStateChannel (fc/state)
            </text>
            <text
              x="485"
              y="414"
              fill="var(--fc-text-secondary)"
              fontSize="9.5"
            >
              跨主机无数据库同步与交接
            </text>
            <text
              x="485"
              y="431"
              fill="var(--fc-amber)"
              fontSize="9"
              className="fc-mono"
            >
              forgecruise/handoff.py
            </text>
          </g>

          {/* 4. Epistemic Firewall LessonInjector Zone */}
          <g
            {...zoneProps(
              "lessons",
              "查看 LessonInjector 经验注入与隔离墙模块 (forgecruise/harness/lessons.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="688"
              y="286"
              width="56"
              height="154"
              rx="8"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("lessons")
                  ? "var(--fc-emerald)"
                  : "var(--fc-emerald-border)"
              }
              strokeWidth={isZoneHighlighted("lessons") ? 2.2 : 1.4}
            />
            <text
              x="716"
              y="364"
              textAnchor="middle"
              fill="var(--fc-emerald)"
              fontSize="9.5"
              fontWeight="700"
              className="fc-mono"
              transform="rotate(-90 716 364)"
            >
              LessonInjector · lessons.yaml
            </text>
          </g>

          {/* 5. Right-Top: 3-Layer Convergent Review */}
          <g
            {...zoneProps(
              "review",
              "查看三层收敛审查与 PoC 沙箱模块 (forgecruise/review.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="774"
              y="54"
              width="398"
              height="162"
              rx="9"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("review")
                  ? "var(--fc-rose)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("review") ? 2.2 : 1.2}
            />

            {/* Stage 1: Sharded Round-0 */}
            <rect
              x="786"
              y="68"
              width="112"
              height="100"
              rx="7"
              fill="var(--fc-rose-bg)"
              fillOpacity="0.65"
              stroke="var(--fc-rose-border)"
              strokeWidth="1"
            />
            <text
              x="795"
              y="88"
              fill="var(--fc-rose)"
              fontSize="10"
              fontWeight="700"
            >
              L1 分片审查
            </text>
            <text
              x="795"
              y="106"
              fill="var(--fc-text)"
              fontSize="10.5"
              fontWeight="700"
            >
              Sharded
            </text>
            <text
              x="795"
              y="121"
              fill="var(--fc-text)"
              fontSize="10.5"
              fontWeight="700"
            >
              Round-0
            </text>
            <text
              x="795"
              y="142"
              fill="var(--fc-text-secondary)"
              fontSize="9"
            >
              冻结增量范围
            </text>
            <text
              x="795"
              y="156"
              fill="var(--fc-text-secondary)"
              fontSize="9"
            >
              独立发现缺陷
            </text>

            {/* Arrow 1 -> 2 */}
            <path
              d="M 898 118 L 916 118"
              fill="none"
              stroke="var(--fc-rose)"
              strokeWidth="1.6"
              markerEnd={markerRose}
            />

            {/* Stage 2: Skeptic Verifier */}
            <rect
              x="918"
              y="68"
              width="112"
              height="100"
              rx="7"
              fill="var(--fc-rose-bg)"
              fillOpacity="0.65"
              stroke="var(--fc-rose-border)"
              strokeWidth="1"
            />
            <text
              x="927"
              y="88"
              fill="var(--fc-rose)"
              fontSize="10"
              fontWeight="700"
            >
              L2 反方证伪
            </text>
            <text
              x="927"
              y="106"
              fill="var(--fc-text)"
              fontSize="10.5"
              fontWeight="700"
            >
              Skeptic
            </text>
            <text
              x="927"
              y="121"
              fill="var(--fc-text)"
              fontSize="10.5"
              fontWeight="700"
            >
              Verifier
            </text>
            <text
              x="927"
              y="142"
              fill="var(--fc-text-secondary)"
              fontSize="9"
            >
              驳回误报噪音
            </text>
            <text
              x="927"
              y="156"
              fill="var(--fc-text-secondary)"
              fontSize="9"
            >
              收敛真实问题
            </text>

            {/* Arrow 2 -> 3 */}
            <path
              d="M 1030 118 L 1048 118"
              fill="none"
              stroke="var(--fc-rose)"
              strokeWidth="1.6"
              markerEnd={markerRose}
            />

            {/* Stage 3: Ephemeral PoC Sandbox */}
            <rect
              x="1050"
              y="68"
              width="112"
              height="100"
              rx="7"
              fill="var(--fc-rose-bg)"
              fillOpacity="0.85"
              stroke="var(--fc-rose)"
              strokeWidth="1.2"
            />
            <text
              x="1059"
              y="88"
              fill="var(--fc-rose)"
              fontSize="10"
              fontWeight="700"
            >
              L3 实证门控
            </text>
            <text
              x="1059"
              y="106"
              fill="var(--fc-text)"
              fontSize="10"
              fontWeight="700"
            >
              Ephemeral PoC
            </text>
            <text
              x="1059"
              y="121"
              fill="var(--fc-text)"
              fontSize="10"
              fontWeight="700"
            >
              Sandbox
            </text>
            <text
              x="1059"
              y="144"
              fill="var(--fc-rose)"
              fontSize="9.5"
              fontWeight="700"
            >
              “无复现，不阻塞”
            </text>

            {/* Footer path */}
            <text
              x="788"
              y="198"
              fill="var(--fc-text-secondary)"
              fontSize="10"
            >
              run_review() 签名级零经验输入 · 彻底隔绝共享提示词盲区
            </text>
            <text
              x="1160"
              y="198"
              textAnchor="end"
              fill="var(--fc-rose)"
              fontSize="9.5"
              className="fc-mono"
            >
              forgecruise/review.py
            </text>
          </g>

          {/* 6. Right-Bottom Zones: Read-Only Observability & Harness */}
          <g
            {...zoneProps(
              "fastapi",
              "查看 FastAPI 只读接口与 SSE 模块 (forgecruise/api/app.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="774"
              y="280"
              width="172"
              height="76"
              rx="8"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("fastapi")
                  ? "var(--fc-emerald)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("fastapi") ? 2.2 : 1.2}
            />
            <text
              x="785"
              y="301"
              fill="var(--fc-text)"
              fontSize="11.5"
              fontWeight="700"
            >
              FastAPI Read-Only
            </text>
            <text
              x="785"
              y="319"
              fill="var(--fc-text-secondary)"
              fontSize="10"
            >
              9 GET 端点 + SSE 事件流
            </text>
            <text
              x="785"
              y="341"
              fill="var(--fc-emerald)"
              fontSize="9.5"
              className="fc-mono"
            >
              forgecruise/api/app.py
            </text>
          </g>

          <g
            {...zoneProps(
              "web-console",
              "查看三视图 Web 工程控制台入口 (web/src/App.tsx)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="974"
              y="280"
              width="198"
              height="76"
              rx="8"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("web-console")
                  ? "var(--fc-emerald)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("web-console") ? 2.2 : 1.2}
            />
            <text
              x="985"
              y="301"
              fill="var(--fc-text)"
              fontSize="11.5"
              fontWeight="700"
            >
              3-View Web Console
            </text>
            <text
              x="985"
              y="319"
              fill="var(--fc-text-secondary)"
              fontSize="10"
            >
              Specs · Runs · Harness (只读)
            </text>
            <text
              x="985"
              y="341"
              fill="var(--fc-emerald)"
              fontSize="9.5"
              className="fc-mono"
            >
              web/src/App.tsx
            </text>
          </g>

          <g
            {...zoneProps(
              "harness",
              "查看 Harness 只读诊断顾问模块 (forgecruise/harness/diagnostics.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="774"
              y="376"
              width="398"
              height="66"
              rx="8"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("harness")
                  ? "var(--fc-emerald)"
                  : "var(--fc-border-strong)"
              }
              strokeWidth={isZoneHighlighted("harness") ? 2.2 : 1.2}
            />
            <text
              x="786"
              y="398"
              fill="var(--fc-text)"
              fontSize="11.5"
              fontWeight="700"
            >
              Harness Read-Only Advisor · 只读诊断与改进建议
            </text>
            <text
              x="786"
              y="416"
              fill="var(--fc-text-secondary)"
              fontSize="10"
            >
              聚合故障遥测 → 生成 candidate 经验建议（须人工 CLI 激活）
            </text>
            <text
              x="1160"
              y="431"
              textAnchor="end"
              fill="var(--fc-emerald)"
              fontSize="9.5"
              className="fc-mono"
            >
              forgecruise/harness/diagnostics.py
            </text>
          </g>

          {/* 7. Bottom Full-Width Backbone: SQLite WAL RuntimeStore & Event Broker */}
          <g
            {...zoneProps(
              "store",
              "查看 SQLite WAL 持久化与单调事件总线 (forgecruise/store.py)",
            )}
          >
            <rect
              className="fc-zone-box"
              x="16"
              y="486"
              width="1168"
              height="82"
              rx="11"
              fill="var(--fc-surface)"
              stroke={
                isZoneHighlighted("store")
                  ? "var(--fc-accent)"
                  : "var(--fc-accent-border)"
              }
              strokeWidth={isZoneHighlighted("store") ? 2.4 : 1.6}
            />
            <rect
              x="16"
              y="486"
              width="1168"
              height="5"
              rx="2.5"
              fill="var(--fc-accent)"
            />
            <text
              x="34"
              y="515"
              fill="var(--fc-text)"
              fontSize="13"
              fontWeight="700"
            >
              SQLite WAL RuntimeStore &amp; Monotonic Event Broker
            </text>
            <text
              x="34"
              y="536"
              fill="var(--fc-text-secondary)"
              fontSize="11"
            >
              全部运行态（active / needs_human / runs / timeline_steps / review_findings / events）均落盘 SQLite WAL，绝不写脏 Git 中的 spec.md 契约文件
            </text>
            <text
              x="34"
              y="555"
              fill="var(--fc-accent)"
              fontSize="10"
              className="fc-mono"
            >
              forgecruise/store.py · WAL Concurrent Read/Write · Monotonic Event Seq → Engine / Daemon / FastAPI SSE
            </text>
            <rect
              x="1044"
              y="506"
              width="124"
              height="24"
              rx="12"
              fill="var(--fc-accent-bg)"
              stroke="var(--fc-accent-border)"
              strokeWidth="1"
            />
            <text
              x="1106"
              y="522"
              textAnchor="middle"
              fill="var(--fc-accent)"
              fontSize="10"
              fontWeight="600"
              className="fc-mono"
            >
              State Backbone
            </text>
          </g>
        </svg>
      </div>
    </section>
  );
}
