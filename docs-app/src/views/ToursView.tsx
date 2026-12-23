import dagre from "@dagrejs/dagre";
import {
  Background,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type Edge,
  type Node,
  type NodeProps,
} from "@xyflow/react";
import {
  Activity,
  ArrowLeft,
  ArrowRight,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Code2,
  Columns3,
  Compass,
  ExternalLink,
  FlaskConical,
  GitBranch,
  Layers,
  Rows2,
  Route,
  Shield,
  Sparkles,
  Terminal,
} from "lucide-react";
import { memo, useEffect, useMemo, useState } from "react";
import { CodeSpotlight } from "../components/CodeSpotlight";
import type {
  ExplorerMeta,
  ResolvedCodeAnchor,
  ThemeMode,
  TourDeepDive,
  TourDocument,
  TourGraphEdge,
  TourGraphNode,
  TourStep,
} from "../types/explorer";
import {
  basenameOf,
  EDGE_SEMANTICS,
  getDomainStyle,
  getEdgeSemantic,
} from "../utils/domainStyles";
import { SafeMarkdown } from "../utils/markdown";

const TOUR_NODE_WIDTH = 216;
const TOUR_NODE_HEIGHT = 86;

type TourVisualState = "active" | "visited" | "upcoming" | "extra";
type TourLayoutMode = "stacked" | "columns";

interface TourCanvasNodeData extends Record<string, unknown> {
  rawNode: TourGraphNode;
  visualState: TourVisualState;
  isActive: boolean;
  isExtra: boolean;
  isInspected: boolean;
}

const TourFlowNode = memo(function TourFlowNode({
  data,
}: NodeProps<Node<TourCanvasNodeData>>) {
  const { rawNode, visualState, isActive, isExtra, isInspected } = data;
  const groupStyle = getDomainStyle(rawNode.group);

  let borderColor = "var(--fc-border)";
  let boxShadow = "var(--fc-shadow-card)";
  let opacity = 0.65;

  if (visualState === "extra") {
    borderColor = "var(--fc-violet)";
    boxShadow = "0 0 0 2px var(--fc-violet-border), var(--fc-shadow-card-hover)";
    opacity = 1;
  } else if (visualState === "active") {
    borderColor = "var(--fc-accent)";
    boxShadow = "0 0 0 2px var(--fc-accent-border), var(--fc-shadow-card-hover)";
    opacity = 1;
  } else if (visualState === "visited") {
    borderColor = "var(--fc-emerald-border)";
    boxShadow = "var(--fc-shadow-card)";
    opacity = 0.85;
  }

  if (isInspected) {
    boxShadow = "0 0 0 2.5px var(--fc-blue), var(--fc-shadow-card-hover)";
    opacity = 1;
  }

  return (
    <div
      data-testid={`tour-node-${rawNode.id}`}
      data-extra={isExtra ? "true" : "false"}
      data-active={isActive ? "true" : "false"}
      data-visual-state={visualState}
      style={{
        width: TOUR_NODE_WIDTH,
        minHeight: TOUR_NODE_HEIGHT,
        borderColor,
        backgroundColor: "var(--fc-surface)",
        boxShadow,
        opacity,
      }}
      className="relative overflow-hidden rounded-lg border px-3 py-2 text-left transition-all"
    >
      {/* Left semantic bar */}
      <div
        aria-hidden="true"
        className="absolute bottom-0 left-0 top-0 w-1"
        style={{
          backgroundColor:
            visualState === "extra"
              ? "var(--fc-violet)"
              : visualState === "visited"
                ? "var(--fc-emerald)"
                : groupStyle.accentColor,
        }}
      />

      {/* Horizontal LR macro handles */}
      <Handle
        id="lr-in"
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
        id="lr-out"
        type="source"
        position={Position.Right}
        style={{
          width: 7,
          height: 7,
          background: "var(--fc-border-strong)",
          border: "1px solid var(--fc-surface)",
        }}
      />
      {/* Vertical downward handles for Level 2 deep-dive sub-track */}
      <Handle
        id="detail-in"
        type="target"
        position={Position.Top}
        style={{
          width: 7,
          height: 7,
          background: isExtra ? "var(--fc-violet)" : "transparent",
          border: isExtra ? "1px solid var(--fc-surface)" : "none",
          opacity: isExtra ? 1 : 0,
        }}
      />
      <Handle
        id="detail-out"
        type="source"
        position={Position.Bottom}
        style={{
          width: 7,
          height: 7,
          background: "var(--fc-violet)",
          border: "1px solid var(--fc-surface)",
          opacity: isActive && !isExtra ? 0.85 : 0,
        }}
      />

      {/* Row 1: Domain dot + status indicator + non-overlapping badge */}
      <div className="flex items-center justify-between gap-1.5 pl-1">
        <div className="flex items-center gap-1.5">
          {visualState === "visited" ? (
            <span
              title="已走过步骤"
              className="inline-flex h-3.5 w-3.5 items-center justify-center rounded-full bg-[var(--fc-emerald-bg)] text-[var(--fc-emerald)]"
            >
              <Check className="h-2.5 w-2.5" />
            </span>
          ) : (
            <span
              className="h-2 w-2 shrink-0 rounded-full"
              style={{
                backgroundColor:
                  visualState === "extra"
                    ? "var(--fc-violet)"
                    : groupStyle.accentColor,
              }}
            />
          )}
          <span className="text-[9.5px] font-medium text-[var(--fc-text-muted)]">
            {visualState === "extra"
              ? "Level 2 细节"
              : visualState === "active"
                ? "当前聚焦"
                : visualState === "visited"
                  ? "已推演"
                  : groupStyle.shortLabel}
          </span>
        </div>

        {isExtra ? (
          <span className="fc-pill fc-pill-violet shrink-0 px-1.5 py-0 text-[9px]">
            细节分支
          </span>
        ) : rawNode.badge ? (
          <span className="fc-pill fc-pill-neutral shrink-0 px-1.5 py-0 text-[9px]">
            {rawNode.badge}
          </span>
        ) : null}
      </div>

      {/* Row 2: Crisp unobstructed label */}
      <div className="mt-1 truncate pl-1 text-[12px] font-semibold leading-snug text-[var(--fc-text)]">
        {rawNode.label}
      </div>

      {/* Row 3: Module path */}
      <div className="fc-mono mt-1 truncate pl-1 text-[10px] text-[var(--fc-text-muted)]">
        {rawNode.module}
      </div>
    </div>
  );
});

const TOUR_NODE_TYPES = {
  tourNode: TourFlowNode,
};

function computeTourGraphLayout(
  baseNodes: TourGraphNode[],
  baseEdges: TourGraphEdge[],
  allSteps: TourStep[],
  activeStepIndex: number,
  activeStep: TourStep,
  activeDeepDive: TourDeepDive | null,
  inspectedNodeId: string,
): {
  nodes: Node<TourCanvasNodeData>[];
  rfEdges: Edge[];
  focusNodeIds: string[];
} {
  const extraNodes = activeDeepDive?.extra_nodes ?? [];
  const extraEdges = activeDeepDive?.extra_edges ?? [];

  const extraNodeIds = new Set(extraNodes.map((n) => n.id));
  const extraEdgeIds = new Set(extraEdges.map((e) => e.id));
  const activeNodeIds = new Set(activeStep.active_nodes);
  const activeEdgeIds = new Set(activeStep.active_edges);

  // Collect macro nodes visited in earlier steps
  const visitedNodeIds = new Set<string>();
  const visitedEdgeIds = new Set<string>();
  for (let i = 0; i < activeStepIndex; i += 1) {
    const st = allSteps[i];
    if (!st) continue;
    for (const nid of st.active_nodes) visitedNodeIds.add(nid);
    for (const eid of st.active_edges) visitedEdgeIds.add(eid);
  }

  // 1. Lay out macro backbone cleanly left-to-right (LR) with dagre
  const g = new dagre.graphlib.Graph();
  g.setDefaultEdgeLabel(() => ({}));
  g.setGraph({
    rankdir: "LR",
    nodesep: 34,
    ranksep: 62,
    marginx: 24,
    marginy: 20,
  });

  for (const node of baseNodes) {
    g.setNode(node.id, { width: TOUR_NODE_WIDTH, height: TOUR_NODE_HEIGHT });
  }
  for (const edge of baseEdges) {
    g.setEdge(edge.from, edge.to);
  }
  dagre.layout(g);

  const macroPosById = new Map<string, { x: number; y: number }>();
  let maxMacroBottomY = 0;

  const nodes: Node<TourCanvasNodeData>[] = baseNodes.map((rawNode) => {
    const pos = g.node(rawNode.id) ?? { x: TOUR_NODE_WIDTH / 2, y: TOUR_NODE_HEIGHT / 2 };
    const x = Math.round(pos.x - TOUR_NODE_WIDTH / 2);
    const y = Math.round(pos.y - TOUR_NODE_HEIGHT / 2);
    macroPosById.set(rawNode.id, { x, y });
    maxMacroBottomY = Math.max(maxMacroBottomY, y + TOUR_NODE_HEIGHT);

    const isActive = activeNodeIds.has(rawNode.id);
    const visualState: TourVisualState = isActive
      ? "active"
      : visitedNodeIds.has(rawNode.id)
        ? "visited"
        : "upcoming";

    return {
      id: rawNode.id,
      type: "tourNode",
      position: { x, y },
      data: {
        rawNode,
        visualState,
        isActive,
        isExtra: false,
        isInspected: rawNode.id === inspectedNodeId,
      },
    };
  });

  // 2. Place Level 2 deep-dive extra_nodes in a dedicated violet row directly beneath the active macro node
  if (extraNodes.length > 0) {
    const anchorCandidates: number[] = [];
    for (const e of extraEdges) {
      const srcPos = macroPosById.get(e.from);
      if (srcPos) anchorCandidates.push(srcPos.x + TOUR_NODE_WIDTH / 2);
    }
    if (anchorCandidates.length === 0) {
      for (const nid of activeStep.active_nodes) {
        const pos = macroPosById.get(nid);
        if (pos) anchorCandidates.push(pos.x + TOUR_NODE_WIDTH / 2);
      }
    }
    const anchorCenterX =
      anchorCandidates.length > 0
        ? anchorCandidates.reduce((a, b) => a + b, 0) / anchorCandidates.length
        : TOUR_NODE_WIDTH / 2 + 24;

    const subGap = 36;
    const totalSubWidth =
      extraNodes.length * TOUR_NODE_WIDTH +
      Math.max(0, extraNodes.length - 1) * subGap;
    const startX = Math.max(20, Math.round(anchorCenterX - totalSubWidth / 2));
    const subRowY = Math.round(maxMacroBottomY + 76);

    extraNodes.forEach((rawNode, idx) => {
      nodes.push({
        id: rawNode.id,
        type: "tourNode",
        position: {
          x: startX + idx * (TOUR_NODE_WIDTH + subGap),
          y: subRowY,
        },
        data: {
          rawNode,
          visualState: "extra",
          isActive: true,
          isExtra: true,
          isInspected: rawNode.id === inspectedNodeId,
        },
      });
    });
  }

  const allRawEdges = [...baseEdges, ...extraEdges];
  const rfEdges: Edge[] = allRawEdges.map((edge) => {
    const isExtra = extraEdgeIds.has(edge.id);
    const isActive = isExtra || activeEdgeIds.has(edge.id);
    const isVisited = !isActive && visitedEdgeIds.has(edge.id);
    const semantic = getEdgeSemantic(edge.kind);
    const stroke = isExtra
      ? "var(--fc-violet)"
      : isVisited
        ? "var(--fc-emerald)"
        : semantic.color;

    const fromIsExtra = extraNodeIds.has(edge.from);
    const toIsExtra = extraNodeIds.has(edge.to);

    let sourceHandle = "lr-out";
    let targetHandle = "lr-in";
    if (!fromIsExtra && toIsExtra) {
      // Downward branching edge from macro track into Level 2 detail sub-track
      sourceHandle = "detail-out";
      targetHandle = "detail-in";
    } else if (fromIsExtra && !toIsExtra) {
      sourceHandle = "lr-out";
      targetHandle = "lr-in";
    }

    return {
      id: edge.id,
      source: edge.from,
      target: edge.to,
      sourceHandle,
      targetHandle,
      label: edge.label ?? undefined,
      animated: isActive,
      markerEnd: {
        type: MarkerType.ArrowClosed,
        width: 14,
        height: 14,
        color: stroke,
      },
      style: {
        stroke,
        strokeWidth: isActive ? 2.2 : 1.4,
        strokeDasharray:
          !fromIsExtra && toIsExtra
            ? "5 3"
            : semantic.strokeDasharray,
        opacity: isActive ? 1 : isVisited ? 0.72 : 0.45,
      },
      labelStyle: {
        fontSize: 10,
        fill: isExtra ? "var(--fc-violet)" : "var(--fc-text-secondary)",
        fontWeight: isActive ? 600 : 400,
      },
      labelBgStyle: {
        fill: "var(--fc-surface)",
        fillOpacity: 0.92,
      },
      labelBgPadding: [4, 2] as [number, number],
      labelBgBorderRadius: 4,
    };
  });

  const focusNodeIds =
    extraNodes.length > 0
      ? [
          ...new Set([
            ...activeStep.active_nodes,
            ...extraNodes.map((n) => n.id),
          ]),
        ]
      : [];

  return { nodes, rfEdges, focusNodeIds };
}

interface TourCausalCanvasProps {
  tour: TourDocument;
  activeStepIndex: number;
  activeStep: TourStep;
  activeDeepDive: TourDeepDive | null;
  layoutMode: TourLayoutMode;
  onJumpToModule: (modulePath: string) => void;
}

function TourCausalCanvasInner({
  tour,
  activeStepIndex,
  activeStep,
  activeDeepDive,
  layoutMode,
  onJumpToModule,
}: TourCausalCanvasProps) {
  const { fitView } = useReactFlow();
  const [inspectedNode, setInspectedNode] = useState<TourGraphNode | null>(
    null,
  );

  useEffect(() => {
    setInspectedNode(null);
  }, [tour.id, activeStep.id]);

  const { nodes, rfEdges, focusNodeIds } = useMemo(
    () =>
      computeTourGraphLayout(
        tour.graph.nodes,
        tour.graph.edges,
        tour.steps,
        activeStepIndex,
        activeStep,
        activeDeepDive,
        inspectedNode?.id ?? "",
      ),
    [
      tour.graph.nodes,
      tour.graph.edges,
      tour.steps,
      activeStepIndex,
      activeStep,
      activeDeepDive,
      inspectedNode?.id,
    ],
  );

  useEffect(() => {
    const timer = window.setTimeout(() => {
      try {
        if (focusNodeIds.length > 0) {
          void fitView({
            nodes: focusNodeIds.map((id) => ({ id })),
            duration: 240,
            padding: 0.22,
            maxZoom: 1.15,
          });
        } else {
          void fitView({ duration: 220, padding: 0.14, maxZoom: 1.12 });
        }
      } catch {
        // Ignore in headless/jsdom environments
      }
    }, 24);
    return () => window.clearTimeout(timer);
  }, [tour.id, activeStep.id, activeDeepDive?.id, layoutMode, focusNodeIds, fitView]);

  const legendKeys = ["control", "data", "guard", "blocked", "async"] as const;
  const stageHeightClass =
    layoutMode === "stacked"
      ? activeDeepDive && activeDeepDive.extra_nodes.length > 0
        ? "h-[390px]"
        : "h-[350px]"
      : "min-h-[460px] flex-1";

  return (
    <div
      className="fc-panel flex h-full flex-col overflow-hidden"
      data-testid="tour-causal-graph"
      data-direction="LR"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3.5 py-2">
        <div className="flex flex-wrap items-center gap-2">
          <GitBranch className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
          <span className="text-[12px] font-semibold text-[var(--fc-text)]">
            横向宏观主干 · 向下钻取底层细节
          </span>
          {activeDeepDive ? (
            <span className="fc-pill fc-pill-violet text-[10.5px]">
              <Sparkles className="h-3 w-3" />
              已展开 {activeDeepDive.extra_nodes.length} 个向下细节节点
            </span>
          ) : (
            <span className="fc-pill fc-pill-neutral text-[10.5px]">
              Level 1 横向因果流
            </span>
          )}
        </div>

        {/* Inline compact legend in stacked header */}
        <div className="hidden flex-wrap items-center gap-2.5 text-[10.5px] text-[var(--fc-text-secondary)] md:flex">
          {legendKeys.map((key) => {
            const sem = EDGE_SEMANTICS[key];
            return (
              <span key={key} className="inline-flex items-center gap-1">
                <span
                  className="inline-block w-3.5"
                  style={{
                    borderTop: `2px ${sem.strokeDasharray ? "dashed" : "solid"} ${sem.color}`,
                  }}
                />
                <span>{sem.labelZh}</span>
              </span>
            );
          })}
        </div>
      </div>

      {/* Selected node jump bar */}
      {inspectedNode ? (
        <div
          data-testid="tour-node-jump-bar"
          className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--fc-blue-border)] bg-[var(--fc-blue-bg)] px-3.5 py-1.5 text-[11.5px]"
        >
          <div className="flex min-w-0 items-center gap-2">
            <span className="font-semibold text-[var(--fc-text)]">
              {inspectedNode.label}
            </span>
            <code className="fc-mono truncate text-[11px] text-[var(--fc-blue)]">
              {inspectedNode.module}
            </code>
          </div>
          <button
            type="button"
            onClick={() => onJumpToModule(inspectedNode.module)}
            className="fc-btn fc-btn-accent px-2.5 py-1 text-[11px]"
          >
            <ExternalLink className="h-3 w-3" />
            <span>在架构图谱中查看 {basenameOf(inspectedNode.module)}</span>
          </button>
        </div>
      ) : null}

      <div className={stageHeightClass}>
        <ReactFlow
          nodes={nodes}
          edges={rfEdges}
          nodeTypes={TOUR_NODE_TYPES}
          fitView
          fitViewOptions={{ padding: 0.14, maxZoom: 1.12 }}
          minZoom={0.28}
          maxZoom={1.6}
          nodesDraggable={false}
          nodesConnectable={false}
          onNodeClick={(_event, node) => {
            const payload = node.data as TourCanvasNodeData | undefined;
            if (payload?.rawNode) {
              setInspectedNode(payload.rawNode);
            }
          }}
          onPaneClick={() => setInspectedNode(null)}
        >
          <Background gap={16} size={1} />
          <Controls showInteractive={false} />
        </ReactFlow>
      </div>
    </div>
  );
}

type SpotlightTab = "code" | "tests";

interface ToursViewProps {
  tours: TourDocument[];
  selectedTourId: string;
  selectedStepId: string;
  selectedDetailId: string;
  theme: ThemeMode;
  explorerMeta: ExplorerMeta | null;
  onSelectTour: (tourId: string) => void;
  onSelectStep: (stepId: string) => void;
  onSelectDetail: (detailId: string) => void;
  onJumpToModule: (modulePath: string) => void;
  onJumpToTrace?: (traceId: string) => void;
  onGoToArchitecture: () => void;
}

export function ToursView({
  tours,
  selectedTourId,
  selectedStepId,
  selectedDetailId,
  theme,
  explorerMeta,
  onSelectTour,
  onSelectStep,
  onSelectDetail,
  onJumpToModule,
  onJumpToTrace,
  onGoToArchitecture,
}: ToursViewProps) {
  const [spotlightTab, setSpotlightTab] = useState<SpotlightTab>("code");
  const [anchorIndex, setAnchorIndex] = useState<number>(0);
  const [layoutMode, setLayoutMode] = useState<TourLayoutMode>("stacked");

  const activeTour = useMemo(() => {
    if (tours.length === 0) return null;
    return tours.find((t) => t.id === selectedTourId) ?? tours[0];
  }, [tours, selectedTourId]);

  const activeStepIndex = useMemo(() => {
    if (!activeTour || activeTour.steps.length === 0) return 0;
    const idx = activeTour.steps.findIndex((s) => s.id === selectedStepId);
    return idx >= 0 ? idx : 0;
  }, [activeTour, selectedStepId]);

  const activeStep = activeTour?.steps[activeStepIndex] ?? null;

  const activeDeepDive = useMemo(() => {
    if (!activeStep || !selectedDetailId) return null;
    return (
      activeStep.deep_dives.find((dd) => dd.id === selectedDetailId) ?? null
    );
  }, [activeStep, selectedDetailId]);

  // Reset anchor selection when step, deep dive, or code/test tab changes
  useEffect(() => {
    setAnchorIndex(0);
  }, [activeTour?.id, activeStep?.id, activeDeepDive?.id, spotlightTab]);

  const activeCodeRefs: ResolvedCodeAnchor[] = activeDeepDive
    ? activeDeepDive.code_refs.length > 0
      ? activeDeepDive.code_refs
      : activeStep?.code_refs ?? []
    : activeStep?.code_refs ?? [];

  const activeTestRefs: ResolvedCodeAnchor[] = activeDeepDive
    ? activeDeepDive.test_refs.length > 0
      ? activeDeepDive.test_refs
      : activeStep?.test_refs ?? []
    : activeStep?.test_refs ?? [];

  const usingFallbackCode =
    Boolean(activeDeepDive) && activeDeepDive?.code_refs.length === 0;
  const usingFallbackTests =
    Boolean(activeDeepDive) && activeDeepDive?.test_refs.length === 0;

  // Keyboard shortcuts: ArrowLeft / ArrowRight for macro steps, Escape to collapse deep dive
  useEffect(() => {
    if (!activeTour || activeTour.steps.length === 0) return;

    const handleKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable)
      ) {
        return;
      }

      if (event.key === "ArrowRight") {
        if (activeStepIndex < activeTour.steps.length - 1) {
          event.preventDefault();
          onSelectStep(activeTour.steps[activeStepIndex + 1].id);
        }
      } else if (event.key === "ArrowLeft") {
        if (activeStepIndex > 0) {
          event.preventDefault();
          onSelectStep(activeTour.steps[activeStepIndex - 1].id);
        }
      } else if (event.key === "Escape" && activeDeepDive) {
        event.preventDefault();
        onSelectDetail("");
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [
    activeTour,
    activeStepIndex,
    activeDeepDive,
    onSelectStep,
    onSelectDetail,
  ]);

  // Empty state when no tours exist yet
  if (!activeTour || !activeStep) {
    return (
      <div
        className="mx-auto max-w-[980px] px-4 py-10 sm:px-6"
        data-testid="tours-empty-state"
      >
        <div className="fc-panel p-8 text-center">
          <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-xl border border-[var(--fc-accent-border)] bg-[var(--fc-accent-bg)] text-[var(--fc-accent)]">
            <Route className="h-6 w-6" />
          </div>
          <h2 className="m-0 mt-4 text-lg font-semibold text-[var(--fc-text)]">
            双粒度实现链路剧场已就绪，等待导览剧本入库
          </h2>
          <p className="mx-auto mt-2 max-w-xl text-[13px] text-[var(--fc-text-secondary)]">
            当前仓库 <code className="fc-mono">docs/zh/tours/</code>{" "}
            目录下暂无已注册的 Walkthrough Tour 剧本（
            <code className="fc-mono">tours: []</code>）。 一旦在{" "}
            <code className="fc-mono">docs/zh/tours/*.md</code>{" "}
            添加经过 AST 符号校验的导览文档，本剧场将自动呈现宏观主干步骤、按需展开的底层实现分支、动态合并因果图以及
            Shiki 高亮真实源码与测试对照。
          </p>
          <div className="mt-5 flex flex-wrap items-center justify-center gap-2.5">
            <span className="fc-pill fc-pill-accent">Level 1 宏观主干推演</span>
            <span className="fc-pill fc-pill-violet">
              Level 2 细节分支按需展开
            </span>
            <span className="fc-pill fc-pill-emerald">
              源码实现 ↔ 验证测试双栏对照
            </span>
          </div>
          <div className="mt-6">
            <button
              type="button"
              onClick={onGoToArchitecture}
              className="fc-btn fc-btn-accent px-4 py-2 text-[12.5px]"
            >
              <Compass className="h-4 w-4" />
              <span>先前往架构图谱探索模块依赖</span>
            </button>
          </div>
        </div>
      </div>
    );
  }

  const displayedAnchors =
    spotlightTab === "code" ? activeCodeRefs : activeTestRefs;
  const activeAnchor =
    displayedAnchors[anchorIndex] ?? displayedAnchors[0] ?? null;

  const totalSteps = activeTour.steps.length;
  const progressPct = Math.round(((activeStepIndex + 1) / totalSteps) * 100);

  const narrativePane = (
    <section
      className={`fc-panel flex flex-col overflow-hidden ${
        layoutMode === "stacked" ? "lg:col-span-5" : "xl:col-span-4"
      }`}
      data-testid="tour-narrative-pane"
    >
      {/* Compact Numbered Stepper Bar & Prev/Next */}
      <div className="border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3.5 py-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            <span className="fc-pill fc-pill-accent fc-mono text-[10.5px]">
              {activeStepIndex + 1}/{totalSteps}
            </span>
            <div className="flex flex-wrap items-center gap-1">
              {activeTour.steps.map((step, idx) => {
                const isCurrent = step.id === activeStep.id;
                const isVisited = idx < activeStepIndex;
                return (
                  <button
                    key={step.id}
                    type="button"
                    onClick={() => onSelectStep(step.id)}
                    title={`${idx + 1}. ${step.title}`}
                    aria-label={`${idx + 1}. ${step.title}`}
                    aria-current={isCurrent ? "step" : undefined}
                    data-testid={`tour-step-btn-${step.id}`}
                    className={`relative inline-flex h-6 min-w-6 cursor-pointer items-center justify-center rounded-md border px-1.5 font-mono text-[11px] font-semibold transition-colors ${
                      isCurrent
                        ? "border-[var(--fc-accent)] bg-[var(--fc-accent)] text-white"
                        : isVisited
                          ? "border-[var(--fc-emerald-border)] bg-[var(--fc-emerald-bg)] text-[var(--fc-emerald)]"
                          : "border-[var(--fc-border)] bg-[var(--fc-surface)] text-[var(--fc-text-secondary)] hover:border-[var(--fc-border-strong)] hover:text-[var(--fc-text)]"
                    }`}
                  >
                    <span>{idx + 1}</span>
                    {step.deep_dives.length > 0 ? (
                      <span
                        aria-hidden="true"
                        className="absolute -right-0.5 -top-0.5 h-1.5 w-1.5 rounded-full bg-[var(--fc-violet)]"
                      />
                    ) : null}
                  </button>
                );
              })}
            </div>
          </div>

          <div className="flex items-center gap-1">
            <button
              type="button"
              onClick={() => {
                if (activeStepIndex > 0) {
                  onSelectStep(activeTour.steps[activeStepIndex - 1].id);
                }
              }}
              disabled={activeStepIndex === 0}
              aria-label="上一步"
              className="fc-btn px-2 py-1 text-[11px]"
            >
              <ArrowLeft className="h-3 w-3" />
              <span>上一步</span>
            </button>
            <button
              type="button"
              onClick={() => {
                if (activeStepIndex < totalSteps - 1) {
                  onSelectStep(activeTour.steps[activeStepIndex + 1].id);
                }
              }}
              disabled={activeStepIndex >= totalSteps - 1}
              aria-label="下一步"
              className="fc-btn fc-btn-accent px-2 py-1 text-[11px]"
            >
              <span>下一步</span>
              <ArrowRight className="h-3 w-3" />
            </button>
          </div>
        </div>

        {/* Slim progress indicator */}
        <div className="mt-2 h-1 w-full overflow-hidden rounded-full bg-[var(--fc-surface-muted)]">
          <div
            className="h-full rounded-full bg-[var(--fc-accent)] transition-all duration-200"
            style={{ width: `${progressPct}%` }}
          />
        </div>
      </div>

      {/* Active Step Narrative + Above-the-fold Deep Dives */}
      <div className="flex-1 space-y-3 overflow-y-auto p-3.5">
        <div className="space-y-1.5">
          <h2 className="m-0 text-[14.5px] font-semibold tracking-tight text-[var(--fc-text)]">
            {activeStepIndex + 1}. {activeStep.title}
          </h2>

          {activeStep.boundary_tags.length > 0 ? (
            <div className="flex flex-wrap gap-1.5">
              {activeStep.boundary_tags.map((tag) => (
                <span key={tag} className="fc-pill fc-pill-amber text-[10px]">
                  <Shield className="h-2.5 w-2.5" />
                  {tag}
                </span>
              ))}
            </div>
          ) : null}
        </div>

        {/* TL;DR Summary */}
        <div className="fc-panel-muted p-2.5">
          <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-[var(--fc-accent)]">
            宏观主干（TL;DR）
          </div>
          <SafeMarkdown markdown={activeStep.summary} compact />
        </div>

        {/* Architectural Why */}
        <div className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-2.5">
          <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-[var(--fc-emerald)]">
            设计取舍与原因（Why）
          </div>
          <SafeMarkdown markdown={activeStep.why} compact />
        </div>

        {/* Level 2 Expandable Deep-Dive Branches */}
        {activeStep.deep_dives.length > 0 ? (
          <div className="space-y-2 pt-0.5">
            <div className="flex items-center justify-between">
              <span className="inline-flex items-center gap-1.5 text-[10.5px] font-semibold uppercase tracking-wider text-[var(--fc-violet)]">
                <Layers className="h-3.5 w-3.5" />
                Level 2 底层实现细节分支
              </span>
              <span className="fc-mono text-[10px] text-[var(--fc-text-muted)]">
                {activeStep.deep_dives.length} 个分支 · Esc 收起
              </span>
            </div>

            {activeStep.deep_dives.map((dd) => {
              const isExpanded = activeDeepDive?.id === dd.id;
              return (
                <div
                  key={dd.id}
                  data-testid={`deep-dive-card-${dd.id}`}
                  data-expanded={isExpanded ? "true" : "false"}
                  className={`overflow-hidden rounded-lg border transition-colors ${
                    isExpanded
                      ? "border-[var(--fc-violet)] bg-[var(--fc-violet-bg)]/35"
                      : "border-[var(--fc-border)] bg-[var(--fc-surface)]"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2 px-3 py-2">
                    <div className="min-w-0">
                      <div className="text-[12px] font-semibold text-[var(--fc-text)]">
                        {dd.title}
                      </div>
                      <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px] text-[var(--fc-text-muted)]">
                        {dd.extra_nodes.length > 0 ? (
                          <span className="fc-pill fc-pill-violet fc-mono px-1.5 py-0 text-[9.5px]">
                            +{dd.extra_nodes.length} 细节节点
                          </span>
                        ) : null}
                        {dd.code_refs.length > 0 ? (
                          <span className="fc-mono">
                            {dd.code_refs.length} 源码锚点
                          </span>
                        ) : null}
                        {dd.test_refs.length > 0 ? (
                          <span className="fc-mono">
                            {dd.test_refs.length} 测试锚点
                          </span>
                        ) : null}
                      </div>
                    </div>

                    <button
                      type="button"
                      aria-expanded={isExpanded}
                      onClick={() => onSelectDetail(isExpanded ? "" : dd.id)}
                      data-testid={`deep-dive-toggle-${dd.id}`}
                      className={`fc-btn shrink-0 px-2.5 py-1 text-[11px] ${
                        isExpanded
                          ? "border-[var(--fc-violet)] bg-[var(--fc-violet-bg)] text-[var(--fc-violet)]"
                          : ""
                      }`}
                    >
                      {isExpanded ? (
                        <>
                          <ChevronDown className="h-3.5 w-3.5" />
                          <span>收起细节</span>
                        </>
                      ) : (
                        <>
                          <ChevronRight className="h-3.5 w-3.5" />
                          <span>向下钻取</span>
                        </>
                      )}
                    </button>
                  </div>

                  {isExpanded ? (
                    <div
                      data-testid={`deep-dive-body-${dd.id}`}
                      className="border-t border-[var(--fc-violet-border)] bg-[var(--fc-surface)] px-3 py-2.5"
                    >
                      <SafeMarkdown markdown={dd.explanation} compact />
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
        ) : null}
      </div>
    </section>
  );

  const spotlightPane = (
    <section
      className={`fc-panel flex flex-col overflow-hidden ${
        layoutMode === "stacked" ? "lg:col-span-7" : "xl:col-span-4"
      }`}
      data-testid="tour-spotlight-pane"
    >
      {/* Consolidated Spotlight Header: Granularity badge + Code/Test Tabs + Anchor selector */}
      <div className="space-y-2 border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3.5 py-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            {activeDeepDive ? (
              <span className="fc-pill fc-pill-violet text-[10.5px]">
                <Sparkles className="h-3 w-3" />
                细节分支：{activeDeepDive.title}
              </span>
            ) : (
              <span className="fc-pill fc-pill-accent text-[10.5px]">
                <Code2 className="h-3 w-3" />
                主干步骤源码
              </span>
            )}
            {activeDeepDive ? (
              <button
                type="button"
                onClick={() => onSelectDetail("")}
                className="fc-btn px-2 py-0.5 text-[10.5px]"
              >
                返回主干
              </button>
            ) : null}
          </div>

          {/* Source vs Test Compact Segmented Tabs */}
          <div
            role="tablist"
            aria-label="源码与验证测试切换"
            className="inline-flex rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] p-0.5"
          >
            <button
              type="button"
              role="tab"
              aria-selected={spotlightTab === "code"}
              onClick={() => setSpotlightTab("code")}
              data-testid="spotlight-tab-code"
              className={`inline-flex cursor-pointer items-center gap-1 rounded border-0 px-2.5 py-1 text-[11.5px] font-medium transition-colors ${
                spotlightTab === "code"
                  ? "bg-[var(--fc-accent-bg)] text-[var(--fc-accent)]"
                  : "bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
              }`}
            >
              <Code2 className="h-3 w-3" />
              <span>源码实现 ({activeCodeRefs.length})</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={spotlightTab === "tests"}
              onClick={() => setSpotlightTab("tests")}
              data-testid="spotlight-tab-tests"
              className={`inline-flex cursor-pointer items-center gap-1 rounded border-0 px-2.5 py-1 text-[11.5px] font-medium transition-colors ${
                spotlightTab === "tests"
                  ? "bg-[var(--fc-emerald-bg)] text-[var(--fc-emerald)]"
                  : "bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
              }`}
            >
              <FlaskConical className="h-3 w-3" />
              <span>验证测试 ({activeTestRefs.length})</span>
            </button>
          </div>
        </div>

        {/* Multi-anchor file pills */}
        {displayedAnchors.length > 1 ? (
          <div className="flex flex-wrap gap-1.5">
            {displayedAnchors.map((anchor, idx) => {
              const isCurrent = idx === anchorIndex;
              return (
                <button
                  key={`${anchor.file}:${anchor.symbol}:${idx}`}
                  type="button"
                  onClick={() => setAnchorIndex(idx)}
                  className={`fc-pill fc-mono cursor-pointer text-[10.5px] transition-opacity ${
                    isCurrent ? "fc-pill-accent" : "fc-pill-neutral"
                  }`}
                >
                  {basenameOf(anchor.file)} · {anchor.symbol}
                </button>
              );
            })}
          </div>
        ) : null}
      </div>

      <div className="flex-1 overflow-y-auto p-3">
        {(spotlightTab === "code" && usingFallbackCode) ||
        (spotlightTab === "tests" && usingFallbackTests) ? (
          <div className="mb-2 rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface-muted)] px-2.5 py-1 text-[11px] text-[var(--fc-text-muted)]">
            当前细节分支未额外指定该类别锚点，继续展示所属主步骤的锚点源码。
          </div>
        ) : null}

        {activeAnchor ? (
          <CodeSpotlight
            file={activeAnchor.file}
            symbol={activeAnchor.symbol}
            label={activeAnchor.label}
            language={activeAnchor.language}
            code={activeAnchor.snippet}
            snippetStartLine={activeAnchor.snippet_start_line}
            highlightStartLine={activeAnchor.start_line}
            highlightEndLine={activeAnchor.end_line}
            truncated={activeAnchor.truncated}
            theme={theme}
            explorerMeta={explorerMeta}
            compactHeader
          />
        ) : (
          <div className="fc-panel-muted py-12 text-center text-[12px] text-[var(--fc-text-muted)]">
            {spotlightTab === "code"
              ? "本步骤未绑定生产源码锚点"
              : "本步骤未绑定验证测试锚点"}
          </div>
        )}
      </div>
    </section>
  );

  return (
    <div
      className="mx-auto max-w-[1620px] space-y-3 px-4 py-3.5 sm:px-6"
      data-testid="tours-theater"
      data-layout-mode={layoutMode}
    >
      {/* Compact Single-Row Tour Switcher Bar (~44px) */}
      <div
        className="fc-panel flex flex-wrap items-center justify-between gap-2 px-3 py-2"
        data-testid="tour-selector-bar"
      >
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          {tours.map((tour) => {
            const isSelected = tour.id === activeTour.id;
            return (
              <button
                key={tour.id}
                type="button"
                title={`${tour.title} — ${tour.subtitle}`}
                onClick={() => onSelectTour(tour.id)}
                data-testid={`tour-card-${tour.id}`}
                aria-pressed={isSelected}
                className={`inline-flex max-w-[205px] cursor-pointer items-center gap-1.5 rounded-md border px-2.5 py-1 text-[11.5px] font-medium transition-colors ${
                  isSelected
                    ? "border-[var(--fc-accent)] bg-[var(--fc-accent-bg)] text-[var(--fc-accent)] shadow-xs"
                    : "border-[var(--fc-border)] bg-[var(--fc-surface-muted)] text-[var(--fc-text-secondary)] hover:border-[var(--fc-border-strong)] hover:text-[var(--fc-text)]"
                }`}
              >
                <span className="fc-mono shrink-0 text-[10.5px] font-bold">
                  #{tour.order}
                </span>
                <span className="truncate">{tour.title}</span>
              </button>
            );
          })}
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <span
            className="hidden items-center gap-1 rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-2 py-1 text-[10.5px] text-[var(--fc-text-secondary)] xl:inline-flex"
            title="入口触发命令"
          >
            <Terminal className="h-3 w-3 text-[var(--fc-accent)]" />
            <code className="fc-mono max-w-[190px] truncate">
              {activeTour.entry_trigger}
            </code>
          </span>

          <span className="fc-mono inline-flex items-center gap-1 text-[11px] text-[var(--fc-text-muted)]">
            <Clock className="h-3 w-3" />
            {activeTour.estimated_minutes}m
          </span>

          {activeTour.related_trace_id && onJumpToTrace ? (
            <button
              type="button"
              data-testid="tour-jump-trace-btn"
              onClick={() => onJumpToTrace(activeTour.related_trace_id!)}
              className="fc-btn px-2 py-1 text-[11px]"
              title="查看该链路对应的真实控制面 Golden Trace"
            >
              <Activity className="h-3 w-3 text-[var(--fc-amber)]" />
              <span>关联轨迹</span>
            </button>
          ) : null}

          {/* Layout Mode Toggle: Stacked (default) <-> 3-Column Ultrawide */}
          <div
            role="group"
            aria-label="导览剧场布局模式"
            className="inline-flex rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-0.5"
          >
            <button
              type="button"
              data-testid="tour-layout-stacked"
              aria-pressed={layoutMode === "stacked"}
              onClick={() => setLayoutMode("stacked")}
              className={`inline-flex cursor-pointer items-center gap-1 rounded border-0 px-2 py-1 text-[11px] font-medium ${
                layoutMode === "stacked"
                  ? "bg-[var(--fc-surface)] text-[var(--fc-accent)] shadow-xs"
                  : "bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
              }`}
            >
              <Rows2 className="h-3 w-3" />
              <span>上图下文</span>
            </button>
            <button
              type="button"
              data-testid="tour-layout-columns"
              aria-pressed={layoutMode === "columns"}
              onClick={() => setLayoutMode("columns")}
              className={`inline-flex cursor-pointer items-center gap-1 rounded border-0 px-2 py-1 text-[11px] font-medium ${
                layoutMode === "columns"
                  ? "bg-[var(--fc-surface)] text-[var(--fc-accent)] shadow-xs"
                  : "bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
              }`}
            >
              <Columns3 className="h-3 w-3" />
              <span>宽屏三栏</span>
            </button>
          </div>
        </div>
      </div>

      {/* Main Theater Workspace */}
      {layoutMode === "stacked" ? (
        <div className="space-y-3.5" data-testid="tour-stacked-layout">
          {/* Top Stage: Full-width Horizontal LR Macro + Downward Detail Graph */}
          <section className="w-full">
            <ReactFlowProvider>
              <TourCausalCanvasInner
                tour={activeTour}
                activeStepIndex={activeStepIndex}
                activeStep={activeStep}
                activeDeepDive={activeDeepDive}
                layoutMode={layoutMode}
                onJumpToModule={onJumpToModule}
              />
            </ReactFlowProvider>
          </section>

          {/* Bottom Split: 42% (5/12) Narrative + 58% (7/12) Wide Shiki Spotlight */}
          <div className="grid grid-cols-1 gap-3.5 lg:grid-cols-12">
            {narrativePane}
            {spotlightPane}
          </div>
        </div>
      ) : (
        /* Ultrawide 3-Column Mode */
        <div
          className="grid grid-cols-1 gap-3.5 xl:grid-cols-12"
          data-testid="tour-columns-layout"
        >
          {narrativePane}
          <section className="min-h-[540px] xl:col-span-4">
            <ReactFlowProvider>
              <TourCausalCanvasInner
                tour={activeTour}
                activeStepIndex={activeStepIndex}
                activeStep={activeStep}
                activeDeepDive={activeDeepDive}
                layoutMode={layoutMode}
                onJumpToModule={onJumpToModule}
              />
            </ReactFlowProvider>
          </section>
          {spotlightPane}
        </div>
      )}
    </div>
  );
}
