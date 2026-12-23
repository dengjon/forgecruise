import dagre from "@dagrejs/dagre";
import {
  Background,
  Controls,
  Handle,
  MarkerType,
  MiniMap,
  Position,
  ReactFlow,
  ReactFlowProvider,
  type Edge,
  type Node,
  type NodeProps,
} from "@xyflow/react";
import {
  ArrowDownLeft,
  ArrowUpRight,
  Box,
  ChevronRight,
  Code2,
  Eye,
  Filter,
  GitBranch,
  Layers,
  Lock,
  Network,
  Route,
  Search,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  X,
} from "lucide-react";
import { memo, useEffect, useMemo, useState } from "react";
import { CodeSpotlight } from "../components/CodeSpotlight";
import type {
  DependencyEdge,
  DomainItem,
  ExplorerMeta,
  ModuleItem,
  ModuleSymbol,
  ResolvedCodeAnchor,
  ThemeMode,
  TourDocument,
} from "../types/explorer";
import { basenameOf, getDomainStyle } from "../utils/domainStyles";
import { renderInlineMarkdown } from "../utils/markdown";
import type { ArchitectureZoom } from "../utils/urlState";

type NodeRelation = "default" | "selected" | "inbound" | "outbound" | "dimmed";
type RuntimeFilter = "all" | "python" | "web";

interface ArchNodeData extends Record<string, unknown> {
  module: ModuleItem;
  relation: NodeRelation;
  maxLoc: number;
  domainOrder: number;
}

const NODE_WIDTH = 244;
const NODE_HEIGHT = 86;

const ModuleGraphNode = memo(function ModuleGraphNode({
  data,
}: NodeProps<Node<ArchNodeData>>) {
  const { module, relation, maxLoc } = data;
  const domainStyle = getDomainStyle(module.domain);
  const locPct = Math.max(8, Math.min(100, Math.round((module.loc / Math.max(1, maxLoc)) * 100)));
  const isPython = module.language === "python";
  const dirLabel = module.path.includes("/")
    ? module.path.slice(0, module.path.lastIndexOf("/"))
    : "";

  let borderColor = "var(--fc-border)";
  let boxShadow = "var(--fc-shadow-card)";
  let ringBadge: { text: string; pillClass: string } | null = null;

  if (relation === "selected") {
    borderColor = "var(--fc-accent)";
    boxShadow = "0 0 0 2px var(--fc-accent-border), var(--fc-shadow-card-hover)";
    ringBadge = { text: "当前选中", pillClass: "fc-pill-accent" };
  } else if (relation === "inbound") {
    borderColor = "var(--fc-blue)";
    boxShadow = "0 0 0 2px var(--fc-blue-border), var(--fc-shadow-card)";
    ringBadge = { text: "上游调用方", pillClass: "fc-pill-blue" };
  } else if (relation === "outbound") {
    borderColor = "var(--fc-emerald)";
    boxShadow = "0 0 0 2px var(--fc-emerald-border), var(--fc-shadow-card)";
    ringBadge = { text: "下游依赖", pillClass: "fc-pill-emerald" };
  }

  return (
    <div
      data-testid={`arch-node-${module.path}`}
      data-relation={relation}
      style={{
        width: NODE_WIDTH,
        minHeight: NODE_HEIGHT,
        borderColor,
        boxShadow,
        opacity: relation === "dimmed" ? 0.22 : 1,
        backgroundColor: "var(--fc-surface)",
      }}
      className="relative overflow-hidden rounded-lg border px-3 py-2.5 text-left transition-all"
    >
      {/* Left domain indicator bar */}
      <div
        aria-hidden="true"
        className="absolute bottom-0 left-0 top-0 w-1"
        style={{ backgroundColor: domainStyle.accentColor }}
      />

      <Handle
        type="target"
        position={Position.Left}
        style={{
          width: 7,
          height: 7,
          background: "var(--fc-border-strong)",
          border: "1px solid var(--fc-surface)",
        }}
      />
      <Handle
        type="source"
        position={Position.Right}
        style={{
          width: 7,
          height: 7,
          background: "var(--fc-border-strong)",
          border: "1px solid var(--fc-surface)",
        }}
      />

      <div className="flex items-center justify-between gap-1.5 pl-1">
        <div className="min-w-0">
          <div className="fc-mono truncate text-[11.5px] font-semibold text-[var(--fc-text)]">
            {basenameOf(module.path)}
          </div>
          <div className="fc-mono truncate text-[9.5px] text-[var(--fc-text-muted)]">
            {dirLabel}
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-1">
          <span
            className={`fc-pill fc-mono px-1.5 py-0 text-[9.5px] ${
              isPython ? "fc-pill-accent" : "fc-pill-emerald"
            }`}
          >
            {isPython ? "PY" : module.language.toUpperCase()}
          </span>
          <span className="fc-pill fc-pill-neutral fc-mono px-1.5 py-0 text-[9.5px]">
            {module.loc}
          </span>
        </div>
      </div>

      <div className="mt-1 truncate pl-1 text-[11px] text-[var(--fc-text-secondary)]">
        {module.title_zh}
      </div>

      {/* LOC visual bar & relation badge */}
      <div className="mt-2 flex items-center justify-between gap-2 pl-1">
        <div className="h-1 flex-1 overflow-hidden rounded-full bg-[var(--fc-surface-muted)]">
          <div
            className="h-full rounded-full"
            style={{
              width: `${locPct}%`,
              backgroundColor: domainStyle.accentColor,
            }}
          />
        </div>
        {ringBadge ? (
          <span className={`fc-pill px-1.5 py-0 text-[9.5px] ${ringBadge.pillClass}`}>
            {ringBadge.text}
          </span>
        ) : (
          <span className="fc-mono text-[9.5px] text-[var(--fc-text-muted)]">
            {module.imported_by.length}↓ / {module.imports.length}↑
          </span>
        )}
      </div>
    </div>
  );
});

const ARCH_NODE_TYPES = {
  moduleNode: ModuleGraphNode,
};

function computeModuleGraphLayout(
  modules: ModuleItem[],
  edges: DependencyEdge[],
  domainOrderById: Map<string, number>,
  selectedModulePath: string,
): { nodes: Node<ArchNodeData>[]; rfEdges: Edge[] } {
  const graph = new dagre.graphlib.Graph();
  graph.setDefaultEdgeLabel(() => ({}));
  graph.setGraph({
    rankdir: "LR",
    nodesep: 28,
    ranksep: 74,
    marginx: 24,
    marginy: 24,
  });

  const visibleSet = new Set(modules.map((m) => m.path));
  const maxLoc = modules.reduce((acc, m) => Math.max(acc, m.loc), 1);

  const selectedMod = modules.find((m) => m.path === selectedModulePath) ?? null;
  const inboundSet = new Set(selectedMod?.imported_by ?? []);
  const outboundSet = new Set(selectedMod?.imports ?? []);

  for (const mod of modules) {
    graph.setNode(mod.path, { width: NODE_WIDTH, height: NODE_HEIGHT });
  }

  const visibleEdges = edges.filter(
    (e) => visibleSet.has(e.from) && visibleSet.has(e.to),
  );
  for (const edge of visibleEdges) {
    graph.setEdge(edge.from, edge.to);
  }

  dagre.layout(graph);

  const nodes: Node<ArchNodeData>[] = modules.map((mod) => {
    const pos = graph.node(mod.path) ?? { x: 0, y: 0 };
    let relation: NodeRelation = "default";
    if (selectedMod) {
      if (mod.path === selectedMod.path) relation = "selected";
      else if (inboundSet.has(mod.path)) relation = "inbound";
      else if (outboundSet.has(mod.path)) relation = "outbound";
      else relation = "dimmed";
    }
    return {
      id: mod.path,
      type: "moduleNode",
      position: {
        x: Math.round(pos.x - NODE_WIDTH / 2),
        y: Math.round(pos.y - NODE_HEIGHT / 2),
      },
      data: {
        module: mod,
        relation,
        maxLoc,
        domainOrder: domainOrderById.get(mod.domain) ?? 99,
      },
    };
  });

  const rfEdges: Edge[] = visibleEdges.map((edge) => {
    const isInbound =
      Boolean(selectedMod) && edge.to === selectedMod?.path;
    const isOutbound =
      Boolean(selectedMod) && edge.from === selectedMod?.path;
    const isDimmed = Boolean(selectedMod) && !isInbound && !isOutbound;

    let stroke = edge.cross_domain
      ? "var(--fc-border-strong)"
      : "var(--fc-text-muted)";
    let strokeWidth = 1.25;

    if (isInbound) {
      stroke = "var(--fc-blue)";
      strokeWidth = 2.2;
    } else if (isOutbound) {
      stroke = "var(--fc-emerald)";
      strokeWidth = 2.2;
    }

    return {
      id: `${edge.from}->${edge.to}`,
      source: edge.from,
      target: edge.to,
      animated: isInbound || isOutbound,
      markerEnd: {
        type: MarkerType.ArrowClosed,
        width: 14,
        height: 14,
        color: stroke,
      },
      style: {
        stroke,
        strokeWidth,
        strokeDasharray: edge.cross_domain ? "5 3" : undefined,
        opacity: isDimmed ? 0.14 : isInbound || isOutbound ? 0.95 : 0.55,
      },
    };
  });

  return { nodes, rfEdges };
}

interface BoundaryWallItem {
  id: string;
  title: string;
  subtitle: string;
  detail: string;
  pillClass: string;
  icon: typeof Lock;
}

const ARCHITECTURAL_BOUNDARY_WALLS: BoundaryWallItem[] = [
  {
    id: "wall-mutation-surface",
    title: "单一状态变更面（Single Mutation Surface）",
    subtitle: "Git 文件 · CLI 命令 · 原生 PR",
    detail: "拒绝 Web 表单直写数据库；所有契约与审批变更均落盘 Git 或经 CLI 驱动。",
    pillClass: "fc-pill-blue",
    icon: Terminal,
  },
  {
    id: "wall-sandbox",
    title: "沙箱 Hook 与环境隔离墙（Sandbox Isolation）",
    subtitle: "-c core.hooksPath=/dev/null · 最小白名单 Env",
    detail: "Worktree 内全部 git 调用禁用仓库 Hook，验证与 Agent 进程剥离敏感 Token。",
    pillClass: "fc-pill-amber",
    icon: Lock,
  },
  {
    id: "wall-epistemic",
    title: "认识论隔离墙（Epistemic Firewall · 0 Lessons -> Review）",
    subtitle: "LessonInjector 仅注入编码 / 自动修复",
    detail: "AgentRunner.run_review() 签名级禁止传入经验，彻底阻断共享提示词盲区。",
    pillClass: "fc-pill-rose",
    icon: ShieldAlert,
  },
  {
    id: "wall-readonly-api",
    title: "只读观测边界（Read-Only API Boundary）",
    subtitle: "100% GET /api/* + SSE /api/events",
    detail: "FastAPI 与三视图运维台零写操作接口，Harness 建议仅作为只读顾问输出。",
    pillClass: "fc-pill-emerald",
    icon: Eye,
  },
];

interface LiveSnippetPayload {
  file: string;
  start_line: number;
  end_line: number;
  snippet_start_line: number;
  snippet_end_line: number;
  snippet: string;
  truncated: boolean;
}

function buildFallbackSymbolCode(symbol: ModuleSymbol): string {
  const lines: string[] = [];
  if (symbol.signature) {
    lines.push(symbol.signature);
  } else {
    lines.push(`# ${symbol.qualified_name}`);
  }
  if (symbol.docstring) {
    const docLines = symbol.docstring.split("\n");
    lines.push(`    """${docLines[0]}`);
    for (let i = 1; i < docLines.length; i += 1) {
      lines.push(`    ${docLines[i]}`);
    }
    lines.push('    """');
  }
  if (symbol.end_line > symbol.start_line) {
    lines.push(
      `    # 完整实现位于 L${symbol.start_line}-L${symbol.end_line}（在 vite dev 模式下可自动载入完整源码上下文）`,
    );
  }
  return lines.join("\n");
}

function findMatchingTourAnchor(
  tours: TourDocument[],
  modulePath: string,
  symbolQualifiedName: string,
): ResolvedCodeAnchor | null {
  for (const tour of tours) {
    for (const step of tour.steps) {
      for (const ref of step.code_refs) {
        if (ref.file === modulePath && ref.symbol === symbolQualifiedName) {
          return ref;
        }
      }
      for (const dd of step.deep_dives) {
        for (const ref of dd.code_refs) {
          if (ref.file === modulePath && ref.symbol === symbolQualifiedName) {
            return ref;
          }
        }
      }
    }
  }
  return null;
}

function findToursForModule(
  tours: TourDocument[],
  modulePath: string,
): TourDocument[] {
  return tours.filter((tour) => {
    if (tour.graph.nodes.some((n) => n.module === modulePath)) return true;
    for (const step of tour.steps) {
      if (step.code_refs.some((r) => r.file === modulePath)) return true;
      for (const dd of step.deep_dives) {
        if (dd.extra_nodes.some((n) => n.module === modulePath)) return true;
        if (dd.code_refs.some((r) => r.file === modulePath)) return true;
      }
    }
    return false;
  });
}

interface ModuleInspectorDrawerProps {
  module: ModuleItem;
  domain: DomainItem | null;
  allModulesByPath: Map<string, ModuleItem>;
  tours: TourDocument[];
  focusedSymbolName?: string;
  theme: ThemeMode;
  explorerMeta: ExplorerMeta | null;
  onSelectModule: (path: string) => void;
  onClose: () => void;
  onJumpToTour: (tourId: string) => void;
}

function ModuleInspectorDrawer({
  module,
  domain,
  allModulesByPath,
  tours,
  focusedSymbolName = "",
  theme,
  explorerMeta,
  onSelectModule,
  onClose,
  onJumpToTour,
}: ModuleInspectorDrawerProps) {
  const [symbolQuery, setSymbolQuery] = useState("");
  const [selectedSymbolName, setSelectedSymbolName] = useState<string>(
    focusedSymbolName,
  );
  const [liveSnippet, setLiveSnippet] = useState<LiveSnippetPayload | null>(
    null,
  );

  // Reset selected symbol when switching modules or focusing a specific symbol
  useEffect(() => {
    setSymbolQuery("");
    if (
      focusedSymbolName &&
      module.symbols.some(
        (s) =>
          s.qualified_name === focusedSymbolName ||
          s.name === focusedSymbolName,
      )
    ) {
      const matched = module.symbols.find(
        (s) =>
          s.qualified_name === focusedSymbolName ||
          s.name === focusedSymbolName,
      );
      setSelectedSymbolName(matched?.qualified_name ?? "");
    } else {
      setSelectedSymbolName(module.symbols[0]?.qualified_name ?? "");
    }
    setLiveSnippet(null);
  }, [module.path, module.symbols, focusedSymbolName]);

  const filteredSymbols = useMemo(() => {
    const q = symbolQuery.trim().toLowerCase();
    if (!q) return module.symbols;
    return module.symbols.filter(
      (sym) =>
        sym.qualified_name.toLowerCase().includes(q) ||
        sym.kind.toLowerCase().includes(q) ||
        sym.signature.toLowerCase().includes(q),
    );
  }, [module.symbols, symbolQuery]);

  const selectedSymbol = useMemo(
    () =>
      module.symbols.find((s) => s.qualified_name === selectedSymbolName) ??
      filteredSymbols[0] ??
      null,
    [module.symbols, selectedSymbolName, filteredSymbols],
  );

  // Fetch verbatim snippet from Vite dev server when available
  useEffect(() => {
    if (!selectedSymbol || explorerMeta?.mode !== "dev") {
      setLiveSnippet(null);
      return;
    }
    let active = true;
    const params = new URLSearchParams({
      file: module.path,
      start: String(selectedSymbol.start_line),
      end: String(selectedSymbol.end_line),
      context: "3",
    });
    fetch(`/__explorer/snippet?${params.toString()}`)
      .then((res) => (res.ok ? res.json() : null))
      .then((payload: LiveSnippetPayload | null) => {
        if (active) setLiveSnippet(payload);
      })
      .catch(() => {
        if (active) setLiveSnippet(null);
      });
    return () => {
      active = false;
    };
  }, [module.path, selectedSymbol, explorerMeta?.mode]);

  const matchedTourAnchor = useMemo(
    () =>
      selectedSymbol
        ? findMatchingTourAnchor(
            tours,
            module.path,
            selectedSymbol.qualified_name,
          )
        : null,
    [tours, module.path, selectedSymbol],
  );

  const linkedTours = useMemo(
    () => findToursForModule(tours, module.path),
    [tours, module.path],
  );

  const domainStyle = getDomainStyle(module.domain);

  return (
    <aside
      data-testid="module-inspector-drawer"
      className="fc-panel flex h-full flex-col overflow-hidden"
    >
      {/* Drawer Header */}
      <div className="flex items-start justify-between gap-3 border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-4 py-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className={`fc-pill ${domainStyle.pillClass}`}>
              {domain?.name_zh ?? domainStyle.shortLabel}
            </span>
            <span className="fc-pill fc-pill-neutral fc-mono">
              {module.language}
            </span>
            <span className="fc-pill fc-pill-neutral fc-mono">
              {module.loc} LOC
            </span>
          </div>
          <h2 className="m-0 text-[14px] font-semibold text-[var(--fc-text)]">
            {module.title_zh}
          </h2>
          <div className="fc-mono truncate text-[11.5px] text-[var(--fc-text-muted)]">
            {module.path}
          </div>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="关闭模块详情抽屉"
          className="fc-btn shrink-0 p-1.5"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>

      {/* Scrollable Body */}
      <div className="flex-1 space-y-4 overflow-y-auto p-4">
        {/* Responsibility */}
        <section className="space-y-1.5">
          <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--fc-text-muted)]">
            模块职责
          </div>
          <p className="m-0 text-[12.5px] leading-relaxed text-[var(--fc-text-secondary)]">
            {module.summary_zh}
          </p>
        </section>

        {/* Key Invariants */}
        {module.invariants_zh.length > 0 ? (
          <section className="space-y-1.5">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[var(--fc-text-muted)]">
              <ShieldCheck className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
              <span>关键架构不变量</span>
            </div>
            <ul className="m-0 list-none space-y-1.5 p-0">
              {module.invariants_zh.map((inv, idx) => (
                <li
                  key={`inv-${idx}`}
                  className="fc-panel-muted px-2.5 py-2 text-[12px] text-[var(--fc-text-secondary)]"
                >
                  {renderInlineMarkdown(inv, `inv-${idx}`)}
                </li>
              ))}
            </ul>
          </section>
        ) : null}

        {/* Inbound & Outbound Jump Pills */}
        <section className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="fc-panel-muted p-2.5">
            <div className="mb-2 flex items-center justify-between text-[11px] font-medium text-[var(--fc-blue)]">
              <span className="flex items-center gap-1">
                <ArrowDownLeft className="h-3.5 w-3.5" />
                上游调用方 ({module.imported_by.length})
              </span>
            </div>
            {module.imported_by.length === 0 ? (
              <div className="text-[11px] text-[var(--fc-text-muted)]">
                无仓内上游引用（顶层入口）
              </div>
            ) : (
              <div className="flex flex-wrap gap-1.5">
                {module.imported_by.map((callerPath) => (
                  <button
                    key={callerPath}
                    type="button"
                    onClick={() => onSelectModule(callerPath)}
                    title={allModulesByPath.get(callerPath)?.title_zh ?? callerPath}
                    className="fc-pill fc-pill-blue fc-mono cursor-pointer transition-opacity hover:opacity-80"
                  >
                    {basenameOf(callerPath)}
                  </button>
                ))}
              </div>
            )}
          </div>

          <div className="fc-panel-muted p-2.5">
            <div className="mb-2 flex items-center justify-between text-[11px] font-medium text-[var(--fc-emerald)]">
              <span className="flex items-center gap-1">
                <ArrowUpRight className="h-3.5 w-3.5" />
                下游依赖 ({module.imports.length})
              </span>
            </div>
            {module.imports.length === 0 ? (
              <div className="text-[11px] text-[var(--fc-text-muted)]">
                无仓内下游依赖（零耦合底座）
              </div>
            ) : (
              <div className="flex flex-wrap gap-1.5">
                {module.imports.map((depPath) => (
                  <button
                    key={depPath}
                    type="button"
                    onClick={() => onSelectModule(depPath)}
                    title={allModulesByPath.get(depPath)?.title_zh ?? depPath}
                    className="fc-pill fc-pill-emerald fc-mono cursor-pointer transition-opacity hover:opacity-80"
                  >
                    {basenameOf(depPath)}
                  </button>
                ))}
              </div>
            )}
          </div>
        </section>

        {/* Linked Walkthrough Tours */}
        {linkedTours.length > 0 ? (
          <section className="space-y-1.5">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[var(--fc-text-muted)]">
              <Route className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
              <span>关联实现链路（点击直跳剧场）</span>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {linkedTours.map((tour) => (
                <button
                  key={tour.id}
                  type="button"
                  onClick={() => onJumpToTour(tour.id)}
                  className="fc-btn fc-btn-accent px-2.5 py-1 text-[11.5px]"
                >
                  <Route className="h-3 w-3" />
                  <span>{tour.title}</span>
                  <ChevronRight className="h-3 w-3" />
                </button>
              ))}
            </div>
          </section>
        ) : null}

        {/* Real AST Symbols */}
        <section className="space-y-2">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[var(--fc-text-muted)]">
              <Code2 className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
              <span>AST 符号清单 ({module.symbols.length})</span>
            </div>
            <div className="relative w-44">
              <Search className="pointer-events-none absolute left-2 top-1/2 h-3 w-3 -translate-y-1/2 text-[var(--fc-text-muted)]" />
              <input
                type="text"
                value={symbolQuery}
                onChange={(e) => setSymbolQuery(e.target.value)}
                placeholder="筛选符号..."
                aria-label="筛选模块符号"
                className="w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] py-1 pl-6 pr-2 text-[11px] text-[var(--fc-text)] outline-none focus:border-[var(--fc-accent)]"
              />
            </div>
          </div>

          <div className="max-h-52 space-y-1 overflow-y-auto rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-1.5">
            {filteredSymbols.length === 0 ? (
              <div className="py-4 text-center text-[11.5px] text-[var(--fc-text-muted)]">
                没有匹配的 AST 符号
              </div>
            ) : (
              filteredSymbols.map((sym) => {
                const isSelected =
                  selectedSymbol?.qualified_name === sym.qualified_name;
                return (
                  <button
                    key={`${sym.qualified_name}-${sym.start_line}`}
                    type="button"
                    onClick={() => setSelectedSymbolName(sym.qualified_name)}
                    data-testid={`symbol-item-${sym.qualified_name}`}
                    className={`flex w-full items-center justify-between gap-2 rounded-md px-2.5 py-1.5 text-left transition-colors ${
                      isSelected
                        ? "border border-[var(--fc-accent-border)] bg-[var(--fc-accent-bg)] text-[var(--fc-text)]"
                        : "border border-transparent hover:bg-[var(--fc-surface)]"
                    }`}
                  >
                    <div className="flex min-w-0 items-center gap-2">
                      <span
                        className={`fc-pill fc-mono px-1.5 py-0 text-[9.5px] ${
                          sym.kind === "protocol"
                            ? "fc-pill-rose"
                            : sym.kind === "class" || sym.kind === "component"
                              ? "fc-pill-accent"
                              : "fc-pill-neutral"
                        }`}
                      >
                        {sym.kind}
                      </span>
                      <span className="fc-mono truncate text-[11.5px] font-medium text-[var(--fc-text)]">
                        {sym.qualified_name}
                      </span>
                    </div>
                    <span className="fc-mono shrink-0 text-[10px] text-[var(--fc-text-muted)]">
                      L{sym.start_line}-{sym.end_line}
                    </span>
                  </button>
                );
              })
            )}
          </div>

          {/* Inline CodeSpotlight preview for selected symbol */}
          {selectedSymbol ? (
            <div className="pt-1">
              <CodeSpotlight
                file={module.path}
                symbol={selectedSymbol.qualified_name}
                label={selectedSymbol.kind}
                language={module.language}
                code={
                  liveSnippet?.snippet ??
                  matchedTourAnchor?.snippet ??
                  buildFallbackSymbolCode(selectedSymbol)
                }
                snippetStartLine={
                  liveSnippet?.snippet_start_line ??
                  matchedTourAnchor?.snippet_start_line ??
                  selectedSymbol.start_line
                }
                highlightStartLine={selectedSymbol.start_line}
                highlightEndLine={
                  liveSnippet || matchedTourAnchor
                    ? selectedSymbol.end_line
                    : selectedSymbol.start_line
                }
                truncated={
                  liveSnippet?.truncated ??
                  matchedTourAnchor?.truncated ??
                  false
                }
                theme={theme}
                explorerMeta={explorerMeta}
                compact
              />
            </div>
          ) : null}
        </section>
      </div>
    </aside>
  );
}

interface ArchitectureViewProps {
  domains: DomainItem[];
  modules: ModuleItem[];
  edges: DependencyEdge[];
  tours: TourDocument[];
  zoom: ArchitectureZoom;
  selectedModulePath: string;
  focusedSymbolName?: string;
  theme: ThemeMode;
  explorerMeta: ExplorerMeta | null;
  onZoomChange: (zoom: ArchitectureZoom) => void;
  onSelectModule: (modulePath: string) => void;
  onJumpToTour: (tourId: string) => void;
}

export function ArchitectureView({
  domains,
  modules,
  edges,
  tours,
  zoom,
  selectedModulePath,
  focusedSymbolName = "",
  theme,
  explorerMeta,
  onZoomChange,
  onSelectModule,
  onJumpToTour,
}: ArchitectureViewProps) {
  const [domainFilter, setDomainFilter] = useState<string>("all");
  const [runtimeFilter, setRuntimeFilter] = useState<RuntimeFilter>("all");
  const [searchQuery, setSearchQuery] = useState<string>("");

  const domainsById = useMemo(
    () => new Map(domains.map((d) => [d.id, d])),
    [domains],
  );
  const domainOrderById = useMemo(
    () => new Map(domains.map((d) => [d.id, d.order])),
    [domains],
  );
  const allModulesByPath = useMemo(
    () => new Map(modules.map((m) => [m.path, m])),
    [modules],
  );

  const selectedModule = selectedModulePath
    ? (allModulesByPath.get(selectedModulePath) ?? null)
    : null;

  const modulesByDomain = useMemo(() => {
    const map = new Map<string, ModuleItem[]>();
    for (const dom of domains) {
      map.set(dom.id, []);
    }
    for (const mod of modules) {
      const list = map.get(mod.domain) ?? [];
      list.push(mod);
      map.set(mod.domain, list);
    }
    return map;
  }, [domains, modules]);

  const filteredModules = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return modules.filter((mod) => {
      if (domainFilter !== "all" && mod.domain !== domainFilter) return false;
      if (runtimeFilter === "python" && mod.language !== "python") return false;
      if (runtimeFilter === "web" && mod.language === "python") return false;
      if (q) {
        const matchPath = mod.path.toLowerCase().includes(q);
        const matchTitle = mod.title_zh.toLowerCase().includes(q);
        const matchSummary = mod.summary_zh.toLowerCase().includes(q);
        if (!matchPath && !matchTitle && !matchSummary) return false;
      }
      return true;
    });
  }, [modules, domainFilter, runtimeFilter, searchQuery]);

  const { nodes, rfEdges } = useMemo(
    () =>
      computeModuleGraphLayout(
        filteredModules,
        edges,
        domainOrderById,
        selectedModulePath,
      ),
    [filteredModules, edges, domainOrderById, selectedModulePath],
  );

  const handleDrillIntoDomain = (domainId: string) => {
    setDomainFilter(domainId);
    setRuntimeFilter("all");
    setSearchQuery("");
    onZoomChange("graph");
  };

  return (
    <div className="mx-auto max-w-[1520px] space-y-4 px-4 py-4 sm:px-6">
      {/* Top Zoom & Filter Toolbar */}
      <div className="fc-panel flex flex-wrap items-center justify-between gap-3 px-4 py-3">
        <div className="flex flex-wrap items-center gap-2">
          <div
            role="tablist"
            aria-label="架构视图缩放层级"
            className="inline-flex rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-0.5"
          >
            <button
              type="button"
              role="tab"
              aria-selected={zoom === "panorama"}
              onClick={() => onZoomChange("panorama")}
              className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-[12px] font-medium transition-colors ${
                zoom === "panorama"
                  ? "bg-[var(--fc-surface)] text-[var(--fc-accent)] shadow-xs"
                  : "text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
              }`}
            >
              <Layers className="h-3.5 w-3.5" />
              <span>L1 系统全景（5 领域）</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={zoom === "graph"}
              onClick={() => onZoomChange("graph")}
              className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-[12px] font-medium transition-colors ${
                zoom === "graph"
                  ? "bg-[var(--fc-surface)] text-[var(--fc-accent)] shadow-xs"
                  : "text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
              }`}
            >
              <Network className="h-3.5 w-3.5" />
              <span>L2 模块依赖图（AST DAG）</span>
            </button>
          </div>

          <span className="fc-pill fc-pill-neutral fc-mono">
            {zoom === "panorama"
              ? `${domains.length} 领域 · ${modules.length} 模块`
              : `显示 ${filteredModules.length}/${modules.length} 模块 · ${rfEdges.length} 条边`}
          </span>
        </div>

        {/* L2 Filter Controls */}
        {zoom === "graph" ? (
          <div className="flex flex-wrap items-center gap-2">
            {/* Runtime Layer */}
            <div className="inline-flex rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-0.5">
              {(
                [
                  { id: "all", label: "全部" },
                  { id: "python", label: "Python" },
                  { id: "web", label: "Web" },
                ] as const
              ).map((item) => (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => setRuntimeFilter(item.id)}
                  className={`rounded px-2.5 py-1 text-[11.5px] font-medium ${
                    runtimeFilter === item.id
                      ? "bg-[var(--fc-surface)] text-[var(--fc-text)] shadow-xs"
                      : "text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                  }`}
                >
                  {item.label}
                </button>
              ))}
            </div>

            {/* Search Input */}
            <div className="relative">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--fc-text-muted)]" />
              <input
                type="text"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="搜索模块路径或职责..."
                aria-label="搜索模块"
                className="w-52 rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] py-1.5 pl-8 pr-2.5 text-[12px] text-[var(--fc-text)] outline-none focus:border-[var(--fc-accent)]"
              />
            </div>

            {selectedModule ? (
              <button
                type="button"
                onClick={() => onSelectModule("")}
                className="fc-btn px-2.5 py-1.5 text-[11.5px]"
              >
                <X className="h-3 w-3" />
                <span>清除选中</span>
              </button>
            ) : null}
          </div>
        ) : null}
      </div>

      {/* Domain filter bar in L2 */}
      {zoom === "graph" ? (
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="mr-1 inline-flex items-center gap-1 text-[11.5px] text-[var(--fc-text-muted)]">
            <Filter className="h-3.5 w-3.5" />
            领域筛选：
          </span>
          <button
            type="button"
            onClick={() => setDomainFilter("all")}
            className={`fc-pill cursor-pointer transition-opacity ${
              domainFilter === "all" ? "fc-pill-accent" : "fc-pill-neutral"
            }`}
          >
            全部领域 ({modules.length})
          </button>
          {domains.map((dom) => {
            const style = getDomainStyle(dom.id);
            const active = domainFilter === dom.id;
            return (
              <button
                key={dom.id}
                type="button"
                onClick={() => setDomainFilter(active ? "all" : dom.id)}
                className={`fc-pill cursor-pointer transition-opacity ${
                  active ? style.pillClass : "fc-pill-neutral"
                }`}
              >
                {dom.order}. {dom.name_zh} ({dom.module_count})
              </button>
            );
          })}
        </div>
      ) : null}

      {/* Main Content + L3 Inspector Split */}
      <div
        className={`grid grid-cols-1 gap-4 ${
          selectedModule ? "xl:grid-cols-12" : ""
        }`}
      >
        <div className={selectedModule ? "xl:col-span-7" : "w-full"}>
          {zoom === "panorama" ? (
            <div className="space-y-4" data-testid="architecture-panorama">
              {/* Explicit 4 Architectural Boundary Walls */}
              <section className="fc-panel p-4">
                <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <ShieldCheck className="h-4 w-4 text-[var(--fc-accent)]" />
                    <h2 className="m-0 text-[13.5px] font-semibold text-[var(--fc-text)]">
                      四大架构硬边界墙（Architectural Boundary Walls）
                    </h2>
                  </div>
                  <span className="text-[11.5px] text-[var(--fc-text-muted)]">
                    由控制面类型边界与运行期校验确定性强制执行
                  </span>
                </div>
                <div className="grid grid-cols-1 gap-2.5 md:grid-cols-2">
                  {ARCHITECTURAL_BOUNDARY_WALLS.map((wall) => {
                    const Icon = wall.icon;
                    return (
                      <div
                        key={wall.id}
                        className="fc-boundary-wall bg-[var(--fc-surface-recessed)] p-3"
                      >
                        <div className="flex items-start justify-between gap-2">
                          <div className="flex items-center gap-1.5 font-semibold text-[var(--fc-text)]">
                            <Icon className="h-3.5 w-3.5 shrink-0 text-[var(--fc-accent)]" />
                            <span className="text-[12.5px]">{wall.title}</span>
                          </div>
                        </div>
                        <div className="mt-1.5">
                          <span className={`fc-pill fc-mono ${wall.pillClass}`}>
                            {wall.subtitle}
                          </span>
                        </div>
                        <p className="m-0 mt-1.5 text-[11.5px] text-[var(--fc-text-secondary)]">
                          {wall.detail}
                        </p>
                      </div>
                    );
                  })}
                </div>
              </section>

              {/* 5-Domain C4 Container Layout */}
              <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
                {domains.map((dom) => {
                  const style = getDomainStyle(dom.id);
                  const domModules = modulesByDomain.get(dom.id) ?? [];
                  const isWide = dom.id === "domain-observability-harness";

                  return (
                    <section
                      key={dom.id}
                      data-testid={`domain-card-${dom.id}`}
                      className={`fc-panel flex flex-col overflow-hidden ${
                        isWide ? "lg:col-span-2" : ""
                      }`}
                    >
                      <div
                        className="flex flex-wrap items-start justify-between gap-2 border-b border-[var(--fc-border)] px-4 py-3"
                        style={{
                          borderTop: `3px solid ${style.accentColor}`,
                        }}
                      >
                        <div className="space-y-0.5">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className={`fc-pill fc-mono ${style.pillClass}`}>
                              Domain 0{dom.order}
                            </span>
                            <h3 className="m-0 text-[14px] font-semibold text-[var(--fc-text)]">
                              {dom.name_zh}
                            </h3>
                          </div>
                          <div className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                            {dom.subtitle_zh}
                          </div>
                        </div>
                        <div className="flex items-center gap-2">
                          <span className="fc-pill fc-pill-neutral fc-mono">
                            {dom.module_count} 模块 · {dom.total_loc.toLocaleString()} LOC
                          </span>
                          <button
                            type="button"
                            onClick={() => handleDrillIntoDomain(dom.id)}
                            className="fc-btn px-2.5 py-1 text-[11.5px]"
                          >
                            <GitBranch className="h-3 w-3 text-[var(--fc-accent)]" />
                            <span>钻取依赖图</span>
                          </button>
                        </div>
                      </div>

                      <div className="space-y-3 p-4">
                        <p className="m-0 text-[12px] text-[var(--fc-text-secondary)]">
                          {dom.description_zh}
                        </p>

                        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                          {domModules.map((mod) => {
                            const isSelected = mod.path === selectedModulePath;
                            return (
                              <button
                                key={mod.path}
                                type="button"
                                onClick={() => onSelectModule(mod.path)}
                                data-testid={`panorama-module-${mod.path}`}
                                className={`fc-card fc-card-interactive flex flex-col gap-1 p-2.5 text-left ${
                                  isSelected
                                    ? "border-[var(--fc-accent)] bg-[var(--fc-accent-bg)]/40"
                                    : ""
                                }`}
                              >
                                <div className="flex items-center justify-between gap-2">
                                  <span className="fc-mono flex min-w-0 items-center gap-1.5 text-[11.5px] font-semibold text-[var(--fc-text)]">
                                    <Box
                                      className="h-3 w-3 shrink-0"
                                      style={{ color: style.accentColor }}
                                    />
                                    <span className="truncate">
                                      {basenameOf(mod.path)}
                                    </span>
                                  </span>
                                  <span className="fc-mono shrink-0 text-[10px] text-[var(--fc-text-muted)]">
                                    {mod.loc} LOC
                                  </span>
                                </div>
                                <div className="truncate text-[11.5px] text-[var(--fc-text-secondary)]">
                                  {mod.title_zh}
                                </div>
                                <div className="fc-mono flex items-center justify-between text-[10px] text-[var(--fc-text-muted)]">
                                  <span className="truncate">{mod.path}</span>
                                  <span className="shrink-0">
                                    {mod.symbols.length} 符号
                                  </span>
                                </div>
                              </button>
                            );
                          })}
                        </div>
                      </div>
                    </section>
                  );
                })}
              </div>
            </div>
          ) : (
            /* L2 Real AST Module Dependency Graph */
            <div
              className="fc-panel flex flex-col overflow-hidden"
              data-testid="architecture-graph"
            >
              {/* Legend bar */}
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-4 py-2 text-[11px] text-[var(--fc-text-secondary)]">
                <div className="flex flex-wrap items-center gap-3">
                  <span className="inline-flex items-center gap-1.5">
                    <span className="h-2.5 w-2.5 rounded-full bg-[var(--fc-accent)]" />
                    当前选中
                  </span>
                  <span className="inline-flex items-center gap-1.5">
                    <span className="h-2.5 w-2.5 rounded-full bg-[var(--fc-blue)]" />
                    上游调用方（imported_by）
                  </span>
                  <span className="inline-flex items-center gap-1.5">
                    <span className="h-2.5 w-2.5 rounded-full bg-[var(--fc-emerald)]" />
                    下游依赖（imports）
                  </span>
                  <span className="inline-flex items-center gap-1.5">
                    <span className="inline-block w-4 border-t border-dashed border-[var(--fc-border-strong)]" />
                    跨领域依赖
                  </span>
                </div>
                <span className="text-[11px] text-[var(--fc-text-muted)]">
                  点击任意节点查看依赖扇入/扇出与 L3 符号源码
                </span>
              </div>

              <div className="h-[640px] w-full">
                {filteredModules.length === 0 ? (
                  <div className="flex h-full flex-col items-center justify-center gap-2 text-[var(--fc-text-muted)]">
                    <Search className="h-6 w-6" />
                    <div className="text-[13px]">没有符合当前筛选条件的模块</div>
                    <button
                      type="button"
                      onClick={() => {
                        setDomainFilter("all");
                        setRuntimeFilter("all");
                        setSearchQuery("");
                      }}
                      className="fc-btn mt-1"
                    >
                      重置筛选
                    </button>
                  </div>
                ) : (
                  <ReactFlowProvider>
                    <ReactFlow
                      nodes={nodes}
                      edges={rfEdges}
                      nodeTypes={ARCH_NODE_TYPES}
                      fitView
                      fitViewOptions={{ padding: 0.14 }}
                      minZoom={0.25}
                      maxZoom={1.6}
                      nodesDraggable={false}
                      nodesConnectable={false}
                      onNodeClick={(_event, node) => {
                        onSelectModule(node.id);
                      }}
                      onPaneClick={() => {
                        if (selectedModulePath) onSelectModule("");
                      }}
                    >
                      <Background gap={18} size={1} />
                      <Controls showInteractive={false} />
                      <MiniMap
                        pannable
                        zoomable
                        nodeColor={(node) => {
                          const data = node.data as ArchNodeData | undefined;
                          if (!data) return "#6366f1";
                          if (data.relation === "selected") return "#4f46e5";
                          if (data.relation === "inbound") return "#2563eb";
                          if (data.relation === "outbound") return "#059669";
                          return "#94a3b8";
                        }}
                      />
                    </ReactFlow>
                  </ReactFlowProvider>
                )}
              </div>
            </div>
          )}
        </div>

        {/* L3 Module Profile & Symbol Inspector Drawer */}
        {selectedModule ? (
          <div className="xl:col-span-5 xl:max-h-[760px]">
            <ModuleInspectorDrawer
              module={selectedModule}
              domain={domainsById.get(selectedModule.domain) ?? null}
              allModulesByPath={allModulesByPath}
              tours={tours}
              focusedSymbolName={focusedSymbolName}
              theme={theme}
              explorerMeta={explorerMeta}
              onSelectModule={onSelectModule}
              onClose={() => onSelectModule("")}
              onJumpToTour={onJumpToTour}
            />
          </div>
        ) : null}
      </div>
    </div>
  );
}
