import {
  Background,
  Controls,
  Handle,
  MarkerType,
  MiniMap,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type Edge,
  type Node,
  type NodeProps,
} from "@xyflow/react";
import {
  ArrowDownLeft,
  ArrowUpRight,
  Box,
  ChevronDown,
  ChevronRight,
  Code2,
  EyeOff,
  Filter,
  Focus,
  GitBranch,
  Layers,
  LayoutGrid,
  Network,
  Route,
  Search,
  ShieldCheck,
  X,
} from "lucide-react";
import { memo, useEffect, useMemo, useState } from "react";
import { CodeSpotlight } from "../components/CodeSpotlight";
import { SystemPanoramaCanvas } from "../components/SystemPanoramaCanvas";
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
import type {
  ArchitectureFocusMode,
  ArchitectureRuntime,
  ArchitectureZoom,
  PanoramaLoopId,
} from "../utils/urlState";

type NodeRelation = "default" | "selected" | "inbound" | "outbound" | "dimmed";

const BASE_NOISE_MODULES = new Set([
  "forgecruise/models.py",
  "forgecruise/config.py",
  "forgecruise/ports.py",
]);

const BRIDGE_PYTHON_PATHS = new Set([
  "forgecruise/api/app.py",
  "forgecruise/models.py",
  "forgecruise/store.py",
  "forgecruise/harness/diagnostics.py",
  "forgecruise/harness/telemetry.py",
]);

const BRIDGE_WEB_PATHS = new Set([
  "web/src/api/client.ts",
  "web/src/App.tsx",
  "web/src/views/SpecsView.tsx",
  "web/src/views/RunsView.tsx",
  "web/src/views/HarnessView.tsx",
]);

interface ArchNodeData extends Record<string, unknown> {
  module: ModuleItem;
  relation: NodeRelation;
  maxLoc: number;
  domainOrder: number;
}

interface SwimlaneBandData extends Record<string, unknown> {
  title: string;
  subtitle: string;
  count: number;
  accentColor: string;
  bgTint: string;
  borderTint: string;
  width: number;
  height: number;
}

const NODE_WIDTH = 248;
const NODE_HEIGHT = 86;
const LANE_PADDING_X = 18;
const LANE_HEADER_H = 54;
const LANE_GAP_X = 44;
const NODE_GAP_Y = 22;

const DOMAIN_HEX_LIGHT: Record<string, string> = {
  "domain-surface": "#2563eb",
  "domain-control-plane": "#4f46e5",
  "domain-sandbox-adapters": "#d97706",
  "domain-review-isolation": "#e11d48",
  "domain-observability-harness": "#059669",
};

const DOMAIN_HEX_DARK: Record<string, string> = {
  "domain-surface": "#60a5fa",
  "domain-control-plane": "#818cf8",
  "domain-sandbox-adapters": "#fbbf24",
  "domain-review-isolation": "#fb7185",
  "domain-observability-harness": "#34d399",
};

const SwimlaneBandNode = memo(function SwimlaneBandNode({
  data,
}: NodeProps<Node<SwimlaneBandData>>) {
  return (
    <div
      style={{
        width: data.width,
        height: data.height,
        borderColor: data.borderTint,
        backgroundColor: "var(--fc-surface)",
      }}
      className="pointer-events-none relative overflow-hidden rounded-xl border border-dashed opacity-90"
    >
      <div
        style={{
          backgroundColor: data.bgTint,
          borderBottom: `1px solid ${data.borderTint}`,
        }}
        className="flex items-center justify-between gap-2 px-3.5 py-2.5"
      >
        <div className="min-w-0">
          <div
            style={{ color: data.accentColor }}
            className="truncate text-[11.5px] font-bold tracking-tight"
          >
            {data.title}
          </div>
          <div className="fc-mono truncate text-[9.5px] text-[var(--fc-text-muted)]">
            {data.subtitle}
          </div>
        </div>
        <span className="fc-pill fc-pill-neutral fc-mono shrink-0 px-1.5 py-0 text-[9.5px]">
          {data.count}
        </span>
      </div>
    </div>
  );
});

const ModuleGraphNode = memo(function ModuleGraphNode({
  data,
}: NodeProps<Node<ArchNodeData>>) {
  const { module, relation, maxLoc } = data;
  const domainStyle = getDomainStyle(module.domain);
  const locPct = Math.max(
    8,
    Math.min(100, Math.round((module.loc / Math.max(1, maxLoc)) * 100)),
  );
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
        opacity: relation === "dimmed" ? 0.28 : 1,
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
          <span
            className={`fc-pill px-1.5 py-0 text-[9.5px] ${ringBadge.pillClass}`}
          >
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
  swimlaneBand: SwimlaneBandNode,
};

function sortByDegreeAndLoc(list: ModuleItem[]): ModuleItem[] {
  return [...list].sort((a, b) => {
    const degA = a.imported_by.length + a.imports.length;
    const degB = b.imported_by.length + b.imports.length;
    if (degB !== degA) return degB - degA;
    if (b.loc !== a.loc) return b.loc - a.loc;
    return a.path.localeCompare(b.path);
  });
}

function classifyWebLane(path: string): "views" | "components" | "foundation" {
  if (path.endsWith("/App.tsx") || path.includes("/views/")) return "views";
  if (path.includes("/components/")) return "components";
  return "foundation";
}

function buildRfEdge(
  id: string,
  source: string,
  target: string,
  options: {
    selectedPath: string;
    crossDomain: boolean;
    label?: string;
    isBridge?: boolean;
  },
): Edge {
  const { selectedPath, crossDomain, label, isBridge = false } = options;
  const isInbound = Boolean(selectedPath) && target === selectedPath;
  const isOutbound = Boolean(selectedPath) && source === selectedPath;
  const isDimmed = Boolean(selectedPath) && !isInbound && !isOutbound && !isBridge;

  let stroke = isBridge
    ? "var(--fc-emerald)"
    : crossDomain
      ? "var(--fc-border-strong)"
      : "var(--fc-text-muted)";
  let strokeWidth = isBridge ? 2.2 : 1.3;

  if (isInbound) {
    stroke = "var(--fc-blue)";
    strokeWidth = 2.3;
  } else if (isOutbound) {
    stroke = "var(--fc-emerald)";
    strokeWidth = 2.3;
  }

  return {
    id,
    source,
    target,
    label,
    animated: isInbound || isOutbound || isBridge,
    markerEnd: {
      type: MarkerType.ArrowClosed,
      width: 14,
      height: 14,
      color: stroke,
    },
    style: {
      stroke,
      strokeWidth,
      strokeDasharray: isBridge
        ? "6 4"
        : crossDomain
          ? "5 3"
          : undefined,
      opacity: isDimmed ? 0.14 : isInbound || isOutbound || isBridge ? 0.96 : 0.56,
    },
    labelStyle: label
      ? {
          fontSize: 10,
          fill: "var(--fc-emerald)",
          fontWeight: 600,
        }
      : undefined,
    labelBgStyle: label
      ? {
          fill: "var(--fc-surface)",
          fillOpacity: 0.94,
        }
      : undefined,
    labelBgPadding: label ? ([5, 2] as [number, number]) : undefined,
    labelBgBorderRadius: label ? 4 : undefined,
  };
}

interface LayoutLaneSpec {
  id: string;
  title: string;
  subtitle: string;
  accentColor: string;
  bgTint: string;
  borderTint: string;
  modules: ModuleItem[];
}

function layoutLanes(
  lanes: LayoutLaneSpec[],
  edges: DependencyEdge[],
  domainOrderById: Map<string, number>,
  selectedModulePath: string,
  hideBaseEdges: boolean,
  syntheticEdges: Array<{ id: string; from: string; to: string; label: string }> = [],
): {
  nodes: Node[];
  rfEdges: Edge[];
  hiddenBaseEdgeCount: number;
} {
  const nonEmptyLanes = lanes.filter((l) => l.modules.length > 0);
  const allVisibleModules = nonEmptyLanes.flatMap((l) => l.modules);
  const visibleSet = new Set(allVisibleModules.map((m) => m.path));
  const maxLoc = allVisibleModules.reduce((acc, m) => Math.max(acc, m.loc), 1);

  const selectedMod =
    allVisibleModules.find((m) => m.path === selectedModulePath) ?? null;
  const inboundSet = new Set(selectedMod?.imported_by ?? []);
  const outboundSet = new Set(selectedMod?.imports ?? []);

  const maxRows = nonEmptyLanes.reduce(
    (acc, lane) => Math.max(acc, lane.modules.length),
    1,
  );
  const laneWidth = NODE_WIDTH + LANE_PADDING_X * 2;
  const laneHeight =
    LANE_HEADER_H +
    16 +
    maxRows * NODE_HEIGHT +
    Math.max(0, maxRows - 1) * NODE_GAP_Y +
    18;

  const nodes: Node[] = [];

  nonEmptyLanes.forEach((lane, colIdx) => {
    const laneX = 20 + colIdx * (laneWidth + LANE_GAP_X);
    const laneY = 20;

    nodes.push({
      id: `lane-${lane.id}`,
      type: "swimlaneBand",
      position: { x: laneX, y: laneY },
      selectable: false,
      draggable: false,
      focusable: false,
      zIndex: -1,
      data: {
        title: lane.title,
        subtitle: lane.subtitle,
        count: lane.modules.length,
        accentColor: lane.accentColor,
        bgTint: lane.bgTint,
        borderTint: lane.borderTint,
        width: laneWidth,
        height: laneHeight,
      } satisfies SwimlaneBandData,
    });

    lane.modules.forEach((mod, rowIdx) => {
      let relation: NodeRelation = "default";
      if (selectedMod) {
        if (mod.path === selectedMod.path) relation = "selected";
        else if (inboundSet.has(mod.path)) relation = "inbound";
        else if (outboundSet.has(mod.path)) relation = "outbound";
        else relation = "dimmed";
      }

      nodes.push({
        id: mod.path,
        type: "moduleNode",
        position: {
          x: laneX + LANE_PADDING_X,
          y: laneY + LANE_HEADER_H + 16 + rowIdx * (NODE_HEIGHT + NODE_GAP_Y),
        },
        zIndex: 1,
        data: {
          module: mod,
          relation,
          maxLoc,
          domainOrder: domainOrderById.get(mod.domain) ?? 99,
        } satisfies ArchNodeData,
      });
    });
  });

  let hiddenBaseEdgeCount = 0;
  const visibleEdges = edges.filter((e) => {
    if (!visibleSet.has(e.from) || !visibleSet.has(e.to)) return false;
    // Automatically reveal all real edges for selected module; filter noisy base targets only in unselected overview
    if (
      hideBaseEdges &&
      !selectedMod &&
      BASE_NOISE_MODULES.has(e.to) &&
      !BASE_NOISE_MODULES.has(e.from)
    ) {
      hiddenBaseEdgeCount += 1;
      return false;
    }
    return true;
  });

  const rfEdges: Edge[] = visibleEdges.map((edge) =>
    buildRfEdge(`${edge.from}->${edge.to}`, edge.from, edge.to, {
      selectedPath: selectedMod?.path ?? "",
      crossDomain: edge.cross_domain,
    }),
  );

  for (const syn of syntheticEdges) {
    if (visibleSet.has(syn.from) && visibleSet.has(syn.to)) {
      rfEdges.push(
        buildRfEdge(syn.id, syn.from, syn.to, {
          selectedPath: selectedMod?.path ?? "",
          crossDomain: true,
          label: syn.label,
          isBridge: true,
        }),
      );
    }
  }

  return { nodes, rfEdges, hiddenBaseEdgeCount };
}

function computeNeighborhoodLayout(
  centerModule: ModuleItem,
  allModulesByPath: Map<string, ModuleItem>,
  edges: DependencyEdge[],
  domainOrderById: Map<string, number>,
): { nodes: Node[]; rfEdges: Edge[] } {
  const inboundModules = sortByDegreeAndLoc(
    centerModule.imported_by
      .filter((p) => p !== centerModule.path)
      .map((p) => allModulesByPath.get(p))
      .filter((m): m is ModuleItem => Boolean(m)),
  );
  const inboundSet = new Set(inboundModules.map((m) => m.path));

  const outboundModules = sortByDegreeAndLoc(
    centerModule.imports
      .filter((p) => p !== centerModule.path && !inboundSet.has(p))
      .map((p) => allModulesByPath.get(p))
      .filter((m): m is ModuleItem => Boolean(m)),
  );

  const allShown = [centerModule, ...inboundModules, ...outboundModules];
  const shownSet = new Set(allShown.map((m) => m.path));
  const maxLoc = allShown.reduce((acc, m) => Math.max(acc, m.loc), 1);

  const maxSideRows = Math.max(1, inboundModules.length, outboundModules.length);
  const laneWidth = NODE_WIDTH + LANE_PADDING_X * 2;
  const colHeight =
    LANE_HEADER_H +
    16 +
    maxSideRows * NODE_HEIGHT +
    Math.max(0, maxSideRows - 1) * NODE_GAP_Y +
    18;

  const leftX = 24;
  const centerX = leftX + laneWidth + 72;
  const rightX = centerX + laneWidth + 72;

  const nodes: Node[] = [
    {
      id: "lane-inbound",
      type: "swimlaneBand",
      position: { x: leftX, y: 20 },
      selectable: false,
      draggable: false,
      focusable: false,
      zIndex: -1,
      data: {
        title: "上游调用方 (imported_by)",
        subtitle: "依赖当前模块的上游调用者",
        count: inboundModules.length,
        accentColor: "var(--fc-blue)",
        bgTint: "var(--fc-blue-bg)",
        borderTint: "var(--fc-blue-border)",
        width: laneWidth,
        height: colHeight,
      } satisfies SwimlaneBandData,
    },
    {
      id: "lane-center",
      type: "swimlaneBand",
      position: { x: centerX, y: 20 },
      selectable: false,
      draggable: false,
      focusable: false,
      zIndex: -1,
      data: {
        title: "当前聚焦模块 (1-Hop 中心)",
        subtitle: centerModule.path,
        count: 1,
        accentColor: "var(--fc-accent)",
        bgTint: "var(--fc-accent-bg)",
        borderTint: "var(--fc-accent-border)",
        width: laneWidth,
        height: colHeight,
      } satisfies SwimlaneBandData,
    },
    {
      id: "lane-outbound",
      type: "swimlaneBand",
      position: { x: rightX, y: 20 },
      selectable: false,
      draggable: false,
      focusable: false,
      zIndex: -1,
      data: {
        title: "下游依赖 (imports)",
        subtitle: "当前模块直接引入的依赖",
        count: outboundModules.length,
        accentColor: "var(--fc-emerald)",
        bgTint: "var(--fc-emerald-bg)",
        borderTint: "var(--fc-emerald-border)",
        width: laneWidth,
        height: colHeight,
      } satisfies SwimlaneBandData,
    },
  ];

  // Center node vertically aligned in the middle of the center lane
  const centerY =
    20 +
    LANE_HEADER_H +
    16 +
    Math.round(((maxSideRows - 1) * (NODE_HEIGHT + NODE_GAP_Y)) / 2);

  nodes.push({
    id: centerModule.path,
    type: "moduleNode",
    position: { x: centerX + LANE_PADDING_X, y: centerY },
    zIndex: 2,
    data: {
      module: centerModule,
      relation: "selected",
      maxLoc,
      domainOrder: domainOrderById.get(centerModule.domain) ?? 99,
    } satisfies ArchNodeData,
  });

  const placeColumn = (
    list: ModuleItem[],
    colX: number,
    relation: NodeRelation,
  ) => {
    const startOffset = Math.round(
      ((maxSideRows - list.length) * (NODE_HEIGHT + NODE_GAP_Y)) / 2,
    );
    list.forEach((mod, idx) => {
      nodes.push({
        id: mod.path,
        type: "moduleNode",
        position: {
          x: colX + LANE_PADDING_X,
          y:
            20 +
            LANE_HEADER_H +
            16 +
            startOffset +
            idx * (NODE_HEIGHT + NODE_GAP_Y),
        },
        zIndex: 1,
        data: {
          module: mod,
          relation,
          maxLoc,
          domainOrder: domainOrderById.get(mod.domain) ?? 99,
        } satisfies ArchNodeData,
      });
    });
  };

  placeColumn(inboundModules, leftX, "inbound");
  placeColumn(outboundModules, rightX, "outbound");

  const rfEdges: Edge[] = edges
    .filter(
      (e) =>
        shownSet.has(e.from) &&
        shownSet.has(e.to) &&
        (e.from === centerModule.path || e.to === centerModule.path),
    )
    .map((e) =>
      buildRfEdge(`${e.from}->${e.to}`, e.from, e.to, {
        selectedPath: centerModule.path,
        crossDomain: e.cross_domain,
      }),
    );

  return { nodes, rfEdges };
}

interface ArchGraphCanvasInnerProps {
  nodes: Node[];
  rfEdges: Edge[];
  theme: ThemeMode;
  showMiniMap: boolean;
  fitTriggerKey: string;
  isNeighborhood: boolean;
  onSelectModule: (path: string) => void;
  onClearSelection: () => void;
}

function ArchGraphCanvasInner({
  nodes,
  rfEdges,
  theme,
  showMiniMap,
  fitTriggerKey,
  isNeighborhood,
  onSelectModule,
  onClearSelection,
}: ArchGraphCanvasInnerProps) {
  const { fitView } = useReactFlow();

  useEffect(() => {
    const timer = window.setTimeout(() => {
      try {
        void fitView({
          duration: 240,
          padding: isNeighborhood ? 0.18 : 0.12,
          maxZoom: isNeighborhood ? 1.15 : 1.05,
        });
      } catch {
        // Ignore in headless/jsdom environments
      }
    }, 24);
    return () => window.clearTimeout(timer);
  }, [fitTriggerKey, isNeighborhood, fitView]);

  const domainHex = theme === "dark" ? DOMAIN_HEX_DARK : DOMAIN_HEX_LIGHT;

  return (
    <ReactFlow
      nodes={nodes}
      edges={rfEdges}
      nodeTypes={ARCH_NODE_TYPES}
      fitView
      fitViewOptions={{
        padding: isNeighborhood ? 0.18 : 0.12,
        maxZoom: isNeighborhood ? 1.15 : 1.05,
      }}
      minZoom={0.22}
      maxZoom={1.6}
      nodesDraggable={false}
      nodesConnectable={false}
      onNodeClick={(_event, node) => {
        if (node.type === "moduleNode") {
          onSelectModule(node.id);
        }
      }}
      onPaneClick={onClearSelection}
    >
      <Background gap={18} size={1} />
      <Controls showInteractive={false} />
      {showMiniMap ? (
        <MiniMap
          pannable
          zoomable
          bgColor={theme === "dark" ? "#121218" : "#ffffff"}
          maskColor={
            theme === "dark"
              ? "rgba(9, 9, 13, 0.72)"
              : "rgba(240, 242, 246, 0.72)"
          }
          nodeColor={(node) => {
            if (node.type !== "moduleNode") return "transparent";
            const data = node.data as ArchNodeData | undefined;
            if (!data) return theme === "dark" ? "#818cf8" : "#4f46e5";
            if (data.relation === "selected") {
              return theme === "dark" ? "#818cf8" : "#4f46e5";
            }
            if (data.relation === "inbound") {
              return theme === "dark" ? "#60a5fa" : "#2563eb";
            }
            if (data.relation === "outbound") {
              return theme === "dark" ? "#34d399" : "#059669";
            }
            return (
              domainHex[data.module.domain] ??
              (theme === "dark" ? "#6e7485" : "#94a3b8")
            );
          }}
        />
      ) : null}
    </ReactFlow>
  );
}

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
                    title={
                      allModulesByPath.get(callerPath)?.title_zh ?? callerPath
                    }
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
                compactHeader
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
  runtime?: ArchitectureRuntime;
  focusMode?: ArchitectureFocusMode;
  activeLoop?: PanoramaLoopId;
  selectedModulePath: string;
  focusedSymbolName?: string;
  theme: ThemeMode;
  explorerMeta: ExplorerMeta | null;
  onZoomChange: (zoom: ArchitectureZoom) => void;
  onRuntimeChange?: (runtime: ArchitectureRuntime) => void;
  onFocusModeChange?: (focus: ArchitectureFocusMode) => void;
  onLoopChange?: (loop: PanoramaLoopId) => void;
  onSelectModule: (modulePath: string) => void;
  onJumpToTour: (tourId: string) => void;
}

export function ArchitectureView({
  domains,
  modules,
  edges,
  tours,
  zoom,
  runtime,
  focusMode,
  activeLoop,
  selectedModulePath,
  focusedSymbolName = "",
  theme,
  explorerMeta,
  onZoomChange,
  onRuntimeChange,
  onFocusModeChange,
  onLoopChange,
  onSelectModule,
  onJumpToTour,
}: ArchitectureViewProps) {
  const [localRuntime, setLocalRuntime] =
    useState<ArchitectureRuntime>("python");
  const [localFocusMode, setLocalFocusMode] =
    useState<ArchitectureFocusMode>("swimlane");
  const [localLoop, setLocalLoop] = useState<PanoramaLoopId>("");
  const [domainFilter, setDomainFilter] = useState<string>("all");
  const [searchQuery, setSearchQuery] = useState<string>("");
  const [hideBaseEdges, setHideBaseEdges] = useState<boolean>(true);
  const [indexOpen, setIndexOpen] = useState<boolean>(false);
  const [indexDomainTab, setIndexDomainTab] = useState<string>("all");

  const currentRuntime = runtime ?? localRuntime;
  const currentFocusMode = focusMode ?? localFocusMode;
  const currentLoop = activeLoop ?? localLoop;

  const setRuntime = (next: ArchitectureRuntime) => {
    setDomainFilter("all");
    if (onRuntimeChange) {
      onRuntimeChange(next);
    } else {
      setLocalRuntime(next);
    }
  };

  const setFocus = (next: ArchitectureFocusMode) => {
    if (onFocusModeChange) {
      onFocusModeChange(next);
    } else {
      setLocalFocusMode(next);
    }
  };

  const setLoop = (next: PanoramaLoopId) => {
    if (onLoopChange) {
      onLoopChange(next);
    } else {
      setLocalLoop(next);
    }
  };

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

  const pythonModules = useMemo(
    () => modules.filter((m) => m.language === "python"),
    [modules],
  );
  const webModules = useMemo(
    () => modules.filter((m) => m.language !== "python"),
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

  // Filter modules for the active runtime view
  const runtimeModules = useMemo(() => {
    if (currentRuntime === "python") return pythonModules;
    if (currentRuntime === "web") return webModules;

    // Cross-Stack Bridge view: Python API/Models/Store/Harness + Web client & 3 views
    const pyBridge = pythonModules.filter((m) => BRIDGE_PYTHON_PATHS.has(m.path));
    const webBridge = webModules.filter((m) => BRIDGE_WEB_PATHS.has(m.path));
    return [
      ...(pyBridge.length > 0 ? pyBridge : pythonModules.slice(0, 3)),
      ...(webBridge.length > 0 ? webBridge : webModules.slice(0, 4)),
    ];
  }, [currentRuntime, pythonModules, webModules]);

  const filteredModules = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return runtimeModules.filter((mod) => {
      if (
        currentRuntime === "python" &&
        domainFilter !== "all" &&
        mod.domain !== domainFilter
      ) {
        return false;
      }
      if (q) {
        const matchPath = mod.path.toLowerCase().includes(q);
        const matchTitle = mod.title_zh.toLowerCase().includes(q);
        const matchSummary = mod.summary_zh.toLowerCase().includes(q);
        if (!matchPath && !matchTitle && !matchSummary) return false;
      }
      return true;
    });
  }, [runtimeModules, currentRuntime, domainFilter, searchQuery]);

  // Build graph layout (1-Hop Neighborhood vs Structured Domain Swimlanes)
  const graphLayout = useMemo(() => {
    if (currentFocusMode === "neighborhood" && selectedModule) {
      const res = computeNeighborhoodLayout(
        selectedModule,
        allModulesByPath,
        edges,
        domainOrderById,
      );
      return {
        nodes: res.nodes,
        rfEdges: res.rfEdges,
        hiddenBaseEdgeCount: 0,
        visibleModuleCount: res.nodes.filter((n) => n.type === "moduleNode")
          .length,
        isNeighborhoodActive: true,
      };
    }

    if (currentRuntime === "python") {
      const orderedDomains = [...domains].sort((a, b) => a.order - b.order);
      const lanes: LayoutLaneSpec[] = orderedDomains.map((dom) => {
        const style = getDomainStyle(dom.id);
        return {
          id: dom.id,
          title: `0${dom.order}. ${dom.name_zh}`,
          subtitle: style.shortLabel,
          accentColor: style.accentColor,
          bgTint: style.bgTint,
          borderTint: style.borderTint,
          modules: sortByDegreeAndLoc(
            filteredModules.filter((m) => m.domain === dom.id),
          ),
        };
      });
      const res = layoutLanes(
        lanes,
        edges,
        domainOrderById,
        selectedModulePath,
        hideBaseEdges,
      );
      return {
        ...res,
        visibleModuleCount: filteredModules.length,
        isNeighborhoodActive: false,
      };
    }

    if (currentRuntime === "web") {
      const lanes: LayoutLaneSpec[] = [
        {
          id: "web-views",
          title: "01. 顶层壳层与三视图",
          subtitle: "App.tsx · Specs / Runs / Harness",
          accentColor: "var(--fc-emerald)",
          bgTint: "var(--fc-emerald-bg)",
          borderTint: "var(--fc-emerald-border)",
          modules: sortByDegreeAndLoc(
            filteredModules.filter((m) => classifyWebLane(m.path) === "views"),
          ),
        },
        {
          id: "web-components",
          title: "02. 表格、抽屉与 DAG 组件",
          subtitle: "web/src/components/*",
          accentColor: "var(--fc-blue)",
          bgTint: "var(--fc-blue-bg)",
          borderTint: "var(--fc-blue-border)",
          modules: sortByDegreeAndLoc(
            filteredModules.filter(
              (m) => classifyWebLane(m.path) === "components",
            ),
          ),
        },
        {
          id: "web-foundation",
          title: "03. 只读 API 客户端与纯工具",
          subtitle: "client.ts · convergence · urlState",
          accentColor: "var(--fc-accent)",
          bgTint: "var(--fc-accent-bg)",
          borderTint: "var(--fc-accent-border)",
          modules: sortByDegreeAndLoc(
            filteredModules.filter(
              (m) => classifyWebLane(m.path) === "foundation",
            ),
          ),
        },
      ];
      const res = layoutLanes(
        lanes,
        edges,
        domainOrderById,
        selectedModulePath,
        false,
      );
      return {
        ...res,
        visibleModuleCount: filteredModules.length,
        isNeighborhoodActive: false,
      };
    }

    // Bridge Runtime: Python Read-Only API & Models -> HTTP/SSE OpenAPI Bridge -> Web Client & Views
    const bridgePy = sortByDegreeAndLoc(
      filteredModules.filter((m) => m.language === "python"),
    );
    const bridgeClient = filteredModules.filter(
      (m) => m.path === "web/src/api/client.ts",
    );
    const bridgeViews = sortByDegreeAndLoc(
      filteredModules.filter(
        (m) => m.language !== "python" && m.path !== "web/src/api/client.ts",
      ),
    );

    const apiMod =
      bridgePy.find((m) => m.path === "forgecruise/api/app.py") ?? bridgePy[0];
    const modelsMod = bridgePy.find((m) => m.path === "forgecruise/models.py");
    const webEntry = bridgeClient[0] ?? bridgeViews[0];

    const syntheticEdges: Array<{
      id: string;
      from: string;
      to: string;
      label: string;
    }> = [];
    if (apiMod && webEntry) {
      syntheticEdges.push({
        id: "bridge-http-sse",
        from: apiMod.path,
        to: webEntry.path,
        label: "GET /api/* + SSE /api/events",
      });
    }
    if (modelsMod && webEntry) {
      syntheticEdges.push({
        id: "bridge-openapi-schema",
        from: modelsMod.path,
        to: webEntry.path,
        label: "OpenAPI → schema.d.ts",
      });
    }

    const lanes: LayoutLaneSpec[] = [
      {
        id: "bridge-python",
        title: "Python 只读控制面出口",
        subtitle: "FastAPI · Models · Store · Harness",
        accentColor: "var(--fc-accent)",
        bgTint: "var(--fc-accent-bg)",
        borderTint: "var(--fc-accent-border)",
        modules: bridgePy,
      },
      {
        id: "bridge-client",
        title: "OpenAPI / SSE 类型安全桥",
        subtitle: "web/src/api/client.ts",
        accentColor: "var(--fc-emerald)",
        bgTint: "var(--fc-emerald-bg)",
        borderTint: "var(--fc-emerald-border)",
        modules: bridgeClient,
      },
      {
        id: "bridge-web-views",
        title: "三视图只读工程控制台",
        subtitle: "Specs · Runs · Harness",
        accentColor: "var(--fc-blue)",
        bgTint: "var(--fc-blue-bg)",
        borderTint: "var(--fc-blue-border)",
        modules: bridgeViews,
      },
    ];

    const res = layoutLanes(
      lanes,
      edges,
      domainOrderById,
      selectedModulePath,
      false,
      syntheticEdges,
    );
    return {
      ...res,
      visibleModuleCount: filteredModules.length,
      isNeighborhoodActive: false,
    };
  }, [
    currentFocusMode,
    currentRuntime,
    selectedModule,
    selectedModulePath,
    allModulesByPath,
    edges,
    domainOrderById,
    domains,
    filteredModules,
    hideBaseEdges,
  ]);

  const handleToggleNeighborhood = (next: ArchitectureFocusMode) => {
    setFocus(next);
    if (next === "neighborhood" && !selectedModule) {
      const preferred =
        (currentRuntime === "web"
          ? webModules.find((m) => m.path === "web/src/App.tsx") ??
            webModules[0]
          : pythonModules.find((m) => m.path === "forgecruise/engine.py") ??
            pythonModules[0]) ?? modules[0];
      if (preferred) {
        onSelectModule(preferred.path);
      }
    }
  };

  const handleDrillIntoDomain = (domainId: string) => {
    setRuntime("python");
    setFocus("swimlane");
    setDomainFilter(domainId);
    setSearchQuery("");
    onZoomChange("graph");
  };

  const handleSelectModuleInGraph = (modulePath: string) => {
    onSelectModule(modulePath);
  };

  const fitTriggerKey = `${zoom}|${currentRuntime}|${currentFocusMode}|${selectedModulePath}|${domainFilter}|${searchQuery}|${Boolean(selectedModule)}`;
  const showMiniMap = !selectedModule && !graphLayout.isNeighborhoodActive;

  const indexFilteredDomains = useMemo(() => {
    if (indexDomainTab === "all") return domains;
    return domains.filter((d) => d.id === indexDomainTab);
  }, [domains, indexDomainTab]);

  return (
    <div className="mx-auto max-w-[1540px] space-y-3.5 px-4 py-4 sm:px-6">
      {/* Top Zoom & Filter Toolbar */}
      <div className="fc-panel flex flex-wrap items-center justify-between gap-2.5 px-4 py-2.5">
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
              className={`inline-flex cursor-pointer items-center gap-1.5 rounded-md border-0 px-3 py-1.5 text-[12px] font-medium transition-colors ${
                zoom === "panorama"
                  ? "bg-[var(--fc-surface)] text-[var(--fc-accent)] shadow-xs"
                  : "bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
              }`}
            >
              <Layers className="h-3.5 w-3.5" />
              <span>L1 系统全景</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={zoom === "graph"}
              onClick={() => onZoomChange("graph")}
              className={`inline-flex cursor-pointer items-center gap-1.5 rounded-md border-0 px-3 py-1.5 text-[12px] font-medium transition-colors ${
                zoom === "graph"
                  ? "bg-[var(--fc-surface)] text-[var(--fc-accent)] shadow-xs"
                  : "bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
              }`}
            >
              <Network className="h-3.5 w-3.5" />
              <span>L2 模块依赖图</span>
            </button>
          </div>

          <span className="fc-pill fc-pill-neutral fc-mono">
            {zoom === "panorama"
              ? `${domains.length} 领域 · ${modules.length} 模块`
              : `${graphLayout.visibleModuleCount} 模块 · ${graphLayout.rfEdges.length} 条边`}
          </span>
        </div>

        {/* L2 Runtime, Focus Mode & Search Controls */}
        {zoom === "graph" ? (
          <div className="flex flex-wrap items-center gap-2">
            {/* Runtime Layer Segmented Control */}
            <div
              role="group"
              aria-label="运行时分层视图"
              className="inline-flex rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-0.5"
            >
              {(
                [
                  {
                    id: "python" as const,
                    label: `Python 控制面 (${pythonModules.length})`,
                  },
                  {
                    id: "web" as const,
                    label: `Web 控制台 (${webModules.length})`,
                  },
                  {
                    id: "bridge" as const,
                    label: "跨域桥接 (OpenAPI/SSE)",
                  },
                ] as const
              ).map((item) => (
                <button
                  key={item.id}
                  type="button"
                  data-testid={`runtime-tab-${item.id}`}
                  aria-pressed={currentRuntime === item.id}
                  onClick={() => {
                    setRuntime(item.id);
                    if (currentFocusMode === "neighborhood") {
                      setFocus("swimlane");
                    }
                  }}
                  className={`cursor-pointer rounded border-0 px-2.5 py-1 text-[11.5px] font-medium transition-colors ${
                    currentRuntime === item.id
                      ? "bg-[var(--fc-surface)] text-[var(--fc-accent)] shadow-xs"
                      : "bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                  }`}
                >
                  {item.label}
                </button>
              ))}
            </div>

            {/* Focus Mode Segmented Control */}
            <div
              role="group"
              aria-label="依赖图视图聚焦模式"
              className="inline-flex rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-0.5"
            >
              <button
                type="button"
                data-testid="focus-mode-swimlane"
                aria-pressed={currentFocusMode === "swimlane"}
                onClick={() => handleToggleNeighborhood("swimlane")}
                className={`inline-flex cursor-pointer items-center gap-1 rounded border-0 px-2 py-1 text-[11.5px] font-medium ${
                  currentFocusMode === "swimlane"
                    ? "bg-[var(--fc-surface)] text-[var(--fc-text)] shadow-xs"
                    : "bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                }`}
              >
                <LayoutGrid className="h-3 w-3" />
                <span>全域泳道</span>
              </button>
              <button
                type="button"
                data-testid="focus-mode-neighborhood"
                aria-pressed={currentFocusMode === "neighborhood"}
                onClick={() => handleToggleNeighborhood("neighborhood")}
                className={`inline-flex cursor-pointer items-center gap-1 rounded border-0 px-2 py-1 text-[11.5px] font-medium ${
                  currentFocusMode === "neighborhood"
                    ? "bg-[var(--fc-surface)] text-[var(--fc-accent)] shadow-xs"
                    : "bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                }`}
              >
                <Focus className="h-3 w-3" />
                <span>邻域聚焦 (1-Hop)</span>
              </button>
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
                className="w-44 rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] py-1 pl-8 pr-2.5 text-[11.5px] text-[var(--fc-text)] outline-none focus:border-[var(--fc-accent)]"
              />
            </div>

            {selectedModule ? (
              <button
                type="button"
                onClick={() => {
                  onSelectModule("");
                  if (currentFocusMode === "neighborhood") {
                    setFocus("swimlane");
                  }
                }}
                className="fc-btn px-2 py-1 text-[11.5px]"
              >
                <X className="h-3 w-3" />
                <span>清除选中</span>
              </button>
            ) : null}
          </div>
        ) : null}
      </div>

      {/* L2 Secondary Filter Strip: Domain filter + Base-module noise filter + Quick 1-Hop CTA */}
      {zoom === "graph" ? (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5">
            {currentRuntime === "python" &&
            !graphLayout.isNeighborhoodActive ? (
              <>
                <span className="mr-0.5 inline-flex items-center gap-1 text-[11.5px] text-[var(--fc-text-muted)]">
                  <Filter className="h-3.5 w-3.5" />
                  领域泳道：
                </span>
                <button
                  type="button"
                  onClick={() => setDomainFilter("all")}
                  className={`fc-pill cursor-pointer transition-opacity ${
                    domainFilter === "all"
                      ? "fc-pill-accent"
                      : "fc-pill-neutral"
                  }`}
                >
                  全部 5 领域 ({pythonModules.length})
                </button>
                {domains.map((dom) => {
                  const style = getDomainStyle(dom.id);
                  const active = domainFilter === dom.id;
                  const pyCount = pythonModules.filter(
                    (m) => m.domain === dom.id,
                  ).length;
                  if (pyCount === 0) return null;
                  return (
                    <button
                      key={dom.id}
                      type="button"
                      onClick={() => setDomainFilter(active ? "all" : dom.id)}
                      className={`fc-pill cursor-pointer transition-opacity ${
                        active ? style.pillClass : "fc-pill-neutral"
                      }`}
                    >
                      {dom.order}. {dom.name_zh} ({pyCount})
                    </button>
                  );
                })}
              </>
            ) : null}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {currentRuntime === "python" &&
            !graphLayout.isNeighborhoodActive ? (
              <button
                type="button"
                data-testid="toggle-base-edges-filter"
                aria-pressed={hideBaseEdges}
                onClick={() => setHideBaseEdges((prev) => !prev)}
                className={`fc-btn px-2.5 py-1 text-[11px] ${
                  hideBaseEdges ? "fc-btn-accent" : ""
                }`}
              >
                <EyeOff className="h-3 w-3" />
                <span>
                  隐藏公共底座高频边 (models/config/ports)
                  {hideBaseEdges && !selectedModule && graphLayout.hiddenBaseEdgeCount > 0
                    ? ` · 已降噪 ${graphLayout.hiddenBaseEdgeCount} 边`
                    : ""}
                </span>
              </button>
            ) : null}

            {selectedModule && !graphLayout.isNeighborhoodActive ? (
              <button
                type="button"
                data-testid="btn-focus-1hop"
                onClick={() => setFocus("neighborhood")}
                className="fc-btn fc-btn-accent px-2.5 py-1 text-[11px]"
              >
                <Focus className="h-3 w-3" />
                <span>聚焦 1-Hop 邻域</span>
              </button>
            ) : null}

            {graphLayout.isNeighborhoodActive ? (
              <button
                type="button"
                data-testid="btn-exit-1hop"
                onClick={() => setFocus("swimlane")}
                className="fc-btn px-2.5 py-1 text-[11px]"
              >
                <LayoutGrid className="h-3 w-3" />
                <span>返回全域泳道</span>
              </button>
            ) : null}
          </div>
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
            <div className="space-y-3.5" data-testid="architecture-panorama">
              {/* Full Interactive Spatial System Panorama */}
              <SystemPanoramaCanvas
                mode="full"
                modules={modules}
                tours={tours}
                activeLoop={currentLoop}
                selectedModulePath={selectedModulePath}
                onLoopChange={setLoop}
                onSelectSubsystem={(modulePath) => onSelectModule(modulePath)}
                onJumpToTour={onJumpToTour}
              />

              {/* Secondary Collapsible Quick Module Index Strip */}
              <section
                className="fc-panel overflow-hidden"
                data-testid="panorama-module-index"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 bg-[var(--fc-surface-recessed)] px-4 py-2.5">
                  <button
                    type="button"
                    data-testid="toggle-module-index"
                    aria-expanded={indexOpen}
                    onClick={() => setIndexOpen((prev) => !prev)}
                    className="flex cursor-pointer items-center gap-2 border-0 bg-transparent p-0 text-left text-[12.5px] font-semibold text-[var(--fc-text)]"
                  >
                    {indexOpen ? (
                      <ChevronDown className="h-4 w-4 text-[var(--fc-accent)]" />
                    ) : (
                      <ChevronRight className="h-4 w-4 text-[var(--fc-accent)]" />
                    )}
                    <span>
                      按 5 领域浏览全部 {modules.length} 个模块（快速文件索引）
                    </span>
                  </button>

                  <div className="flex flex-wrap items-center gap-1.5">
                    {domains.map((dom) => {
                      const style = getDomainStyle(dom.id);
                      const isTabActive = indexOpen && indexDomainTab === dom.id;
                      return (
                        <button
                          key={dom.id}
                          type="button"
                          data-testid={`domain-card-${dom.id}`}
                          onClick={() => {
                            if (indexOpen && indexDomainTab === dom.id) {
                              setIndexDomainTab("all");
                            } else {
                              setIndexOpen(true);
                              setIndexDomainTab(dom.id);
                            }
                          }}
                          className={`fc-pill cursor-pointer text-[10.5px] transition-opacity ${
                            isTabActive ? style.pillClass : "fc-pill-neutral"
                          }`}
                        >
                          0{dom.order}. {style.shortLabel} ({dom.module_count})
                        </button>
                      );
                    })}
                  </div>
                </div>

                {indexOpen ? (
                  <div className="space-y-3 border-t border-[var(--fc-border)] p-4">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <button
                          type="button"
                          onClick={() => setIndexDomainTab("all")}
                          className={`fc-pill cursor-pointer text-[10.5px] ${
                            indexDomainTab === "all"
                              ? "fc-pill-accent"
                              : "fc-pill-neutral"
                          }`}
                        >
                          全部领域 ({modules.length})
                        </button>
                      </div>
                      <button
                        type="button"
                        onClick={() => {
                          setRuntime("python");
                          setFocus("swimlane");
                          onZoomChange("graph");
                        }}
                        className="fc-btn px-2.5 py-1 text-[11px]"
                      >
                        <GitBranch className="h-3 w-3 text-[var(--fc-accent)]" />
                        <span>进入 L2 泳道依赖图</span>
                      </button>
                    </div>

                    <div className="space-y-3">
                      {indexFilteredDomains.map((dom) => {
                        const style = getDomainStyle(dom.id);
                        const domModules = modulesByDomain.get(dom.id) ?? [];
                        return (
                          <div
                            key={dom.id}
                            className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-3"
                          >
                            <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                              <div className="flex items-center gap-2">
                                <span
                                  className={`fc-pill fc-mono text-[10px] ${style.pillClass}`}
                                >
                                  0{dom.order}
                                </span>
                                <span className="text-[12.5px] font-semibold text-[var(--fc-text)]">
                                  {dom.name_zh}
                                </span>
                                <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                                  {dom.module_count} 模块 ·{" "}
                                  {dom.total_loc.toLocaleString()} LOC
                                </span>
                              </div>
                              <button
                                type="button"
                                onClick={() => handleDrillIntoDomain(dom.id)}
                                className="fc-btn px-2 py-0.5 text-[11px]"
                              >
                                <GitBranch className="h-3 w-3 text-[var(--fc-accent)]" />
                                <span>钻取此领域</span>
                              </button>
                            </div>

                            <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2 lg:grid-cols-3">
                              {domModules.map((mod) => {
                                const isSelected =
                                  mod.path === selectedModulePath;
                                return (
                                  <button
                                    key={mod.path}
                                    type="button"
                                    onClick={() => onSelectModule(mod.path)}
                                    data-testid={`panorama-module-${mod.path}`}
                                    className={`fc-card fc-card-interactive flex items-center justify-between gap-2 px-2.5 py-2 text-left ${
                                      isSelected
                                        ? "border-[var(--fc-accent)] bg-[var(--fc-accent-bg)]/45"
                                        : ""
                                    }`}
                                  >
                                    <div className="min-w-0">
                                      <div className="fc-mono flex items-center gap-1.5 text-[11px] font-semibold text-[var(--fc-text)]">
                                        <Box
                                          className="h-3 w-3 shrink-0"
                                          style={{ color: style.accentColor }}
                                        />
                                        <span className="truncate">
                                          {basenameOf(mod.path)}
                                        </span>
                                      </div>
                                      <div className="truncate text-[10.5px] text-[var(--fc-text-secondary)]">
                                        {mod.title_zh}
                                      </div>
                                    </div>
                                    <span className="fc-mono shrink-0 text-[10px] text-[var(--fc-text-muted)]">
                                      {mod.loc}
                                    </span>
                                  </button>
                                );
                              })}
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                ) : null}
              </section>
            </div>
          ) : (
            /* L2 Layered Swimlane & 1-Hop Neighborhood Dependency Graph */
            <div
              className="fc-panel flex flex-col overflow-hidden"
              data-testid="architecture-graph"
              data-runtime={currentRuntime}
              data-focus-mode={
                graphLayout.isNeighborhoodActive ? "neighborhood" : "swimlane"
              }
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
                    {currentRuntime === "bridge"
                      ? "HTTP GET / SSE 跨域桥"
                      : "跨领域依赖"}
                  </span>
                </div>
                <span className="text-[11px] text-[var(--fc-text-muted)]">
                  {graphLayout.isNeighborhoodActive
                    ? "1-Hop 邻域聚焦中：点击任意邻接节点可切换中心"
                    : "点击任意模块高亮扇入/扇出，并可一键聚焦 1-Hop 邻域"}
                </span>
              </div>

              <div className="h-[640px] w-full">
                {graphLayout.visibleModuleCount === 0 ? (
                  <div className="flex h-full flex-col items-center justify-center gap-2 text-[var(--fc-text-muted)]">
                    <Search className="h-6 w-6" />
                    <div className="text-[13px]">
                      没有符合当前筛选条件的模块
                    </div>
                    <button
                      type="button"
                      onClick={() => {
                        setDomainFilter("all");
                        setSearchQuery("");
                      }}
                      className="fc-btn mt-1"
                    >
                      重置筛选
                    </button>
                  </div>
                ) : (
                  <ReactFlowProvider>
                    <ArchGraphCanvasInner
                      nodes={graphLayout.nodes}
                      rfEdges={graphLayout.rfEdges}
                      theme={theme}
                      showMiniMap={showMiniMap}
                      fitTriggerKey={fitTriggerKey}
                      isNeighborhood={graphLayout.isNeighborhoodActive}
                      onSelectModule={handleSelectModuleInGraph}
                      onClearSelection={() => {
                        if (
                          selectedModulePath &&
                          currentFocusMode !== "neighborhood"
                        ) {
                          onSelectModule("");
                        }
                      }}
                    />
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
