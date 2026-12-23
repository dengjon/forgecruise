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
  ArrowLeft,
  ArrowRight,
  ChevronDown,
  ChevronRight,
  Clock,
  Code2,
  Compass,
  ExternalLink,
  FlaskConical,
  GitBranch,
  Layers,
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

const TOUR_NODE_WIDTH = 228;
const TOUR_NODE_HEIGHT = 76;

interface TourCanvasNodeData extends Record<string, unknown> {
  rawNode: TourGraphNode;
  isActive: boolean;
  isExtra: boolean;
  isInspected: boolean;
}

const TourFlowNode = memo(function TourFlowNode({
  data,
}: NodeProps<Node<TourCanvasNodeData>>) {
  const { rawNode, isActive, isExtra, isInspected } = data;
  const groupStyle = getDomainStyle(rawNode.group);

  let borderColor = "var(--fc-border)";
  let bgColor = "var(--fc-surface)";
  let boxShadow = "var(--fc-shadow-card)";

  if (isExtra) {
    borderColor = "var(--fc-violet)";
    bgColor = "var(--fc-surface)";
    boxShadow = "0 0 0 2px var(--fc-violet-border), var(--fc-shadow-card-hover)";
  } else if (isActive) {
    borderColor = "var(--fc-accent)";
    boxShadow = "0 0 0 2px var(--fc-accent-border), var(--fc-shadow-card-hover)";
  }
  if (isInspected) {
    boxShadow = "0 0 0 2.5px var(--fc-blue), var(--fc-shadow-card-hover)";
  }

  return (
    <div
      data-testid={`tour-node-${rawNode.id}`}
      data-extra={isExtra ? "true" : "false"}
      data-active={isActive ? "true" : "false"}
      style={{
        width: TOUR_NODE_WIDTH,
        minHeight: TOUR_NODE_HEIGHT,
        borderColor,
        backgroundColor: bgColor,
        boxShadow,
        opacity: isActive || isExtra ? 1 : 0.36,
      }}
      className="relative overflow-hidden rounded-lg border px-3 py-2 text-left transition-all"
    >
      <div
        aria-hidden="true"
        className="absolute bottom-0 left-0 top-0 w-1"
        style={{
          backgroundColor: isExtra ? "var(--fc-violet)" : groupStyle.accentColor,
        }}
      />
      <Handle
        type="target"
        position={Position.Top}
        style={{
          width: 7,
          height: 7,
          background: "var(--fc-border-strong)",
          border: "1px solid var(--fc-surface)",
        }}
      />
      <Handle
        type="source"
        position={Position.Bottom}
        style={{
          width: 7,
          height: 7,
          background: "var(--fc-border-strong)",
          border: "1px solid var(--fc-surface)",
        }}
      />

      <div className="flex items-start justify-between gap-1.5 pl-1">
        <div className="min-w-0 text-[12px] font-semibold leading-snug text-[var(--fc-text)]">
          {rawNode.label}
        </div>
        {isExtra ? (
          <span className="fc-pill fc-pill-violet shrink-0 px-1.5 py-0 text-[9.5px]">
            细节分支
          </span>
        ) : rawNode.badge ? (
          <span className="fc-pill fc-pill-neutral shrink-0 px-1.5 py-0 text-[9.5px]">
            {rawNode.badge}
          </span>
        ) : null}
      </div>

      <div className="fc-mono mt-1.5 truncate pl-1 text-[10px] text-[var(--fc-text-muted)]">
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
  activeStep: TourStep,
  activeDeepDive: TourDeepDive | null,
  inspectedNodeId: string,
): { nodes: Node<TourCanvasNodeData>[]; rfEdges: Edge[] } {
  const extraNodes = activeDeepDive?.extra_nodes ?? [];
  const extraEdges = activeDeepDive?.extra_edges ?? [];
  const allRawNodes = [...baseNodes, ...extraNodes];
  const allRawEdges = [...baseEdges, ...extraEdges];

  const extraNodeIds = new Set(extraNodes.map((n) => n.id));
  const extraEdgeIds = new Set(extraEdges.map((e) => e.id));
  const activeNodeIds = new Set(activeStep.active_nodes);
  const activeEdgeIds = new Set(activeStep.active_edges);

  const g = new dagre.graphlib.Graph();
  g.setDefaultEdgeLabel(() => ({}));
  g.setGraph({
    rankdir: "TB",
    nodesep: 30,
    ranksep: 58,
    marginx: 20,
    marginy: 20,
  });

  for (const node of allRawNodes) {
    g.setNode(node.id, { width: TOUR_NODE_WIDTH, height: TOUR_NODE_HEIGHT });
  }
  for (const edge of allRawEdges) {
    g.setEdge(edge.from, edge.to);
  }
  dagre.layout(g);

  const nodes: Node<TourCanvasNodeData>[] = allRawNodes.map((rawNode) => {
    const pos = g.node(rawNode.id) ?? { x: 0, y: 0 };
    const isExtra = extraNodeIds.has(rawNode.id);
    const isActive = isExtra || activeNodeIds.has(rawNode.id);
    return {
      id: rawNode.id,
      type: "tourNode",
      position: {
        x: Math.round(pos.x - TOUR_NODE_WIDTH / 2),
        y: Math.round(pos.y - TOUR_NODE_HEIGHT / 2),
      },
      data: {
        rawNode,
        isActive,
        isExtra,
        isInspected: rawNode.id === inspectedNodeId,
      },
    };
  });

  const rfEdges: Edge[] = allRawEdges.map((edge) => {
    const isExtra = extraEdgeIds.has(edge.id);
    const isActive = isExtra || activeEdgeIds.has(edge.id);
    const semantic = getEdgeSemantic(edge.kind);
    const stroke = isExtra ? "var(--fc-violet)" : semantic.color;

    return {
      id: edge.id,
      source: edge.from,
      target: edge.to,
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
        strokeWidth: isActive ? 2.2 : 1.25,
        strokeDasharray: semantic.strokeDasharray,
        opacity: isActive ? 1 : 0.28,
      },
      labelStyle: {
        fontSize: 10.5,
        fill: "var(--fc-text-secondary)",
        fontWeight: isActive ? 600 : 400,
      },
      labelBgStyle: {
        fill: "var(--fc-surface)",
        fillOpacity: 0.9,
      },
      labelBgPadding: [4, 2] as [number, number],
      labelBgBorderRadius: 4,
    };
  });

  return { nodes, rfEdges };
}

interface TourCausalCanvasProps {
  tour: TourDocument;
  activeStep: TourStep;
  activeDeepDive: TourDeepDive | null;
  onJumpToModule: (modulePath: string) => void;
}

function TourCausalCanvasInner({
  tour,
  activeStep,
  activeDeepDive,
  onJumpToModule,
}: TourCausalCanvasProps) {
  const { fitView } = useReactFlow();
  const [inspectedNode, setInspectedNode] = useState<TourGraphNode | null>(
    null,
  );

  useEffect(() => {
    setInspectedNode(null);
  }, [tour.id, activeStep.id]);

  const { nodes, rfEdges } = useMemo(
    () =>
      computeTourGraphLayout(
        tour.graph.nodes,
        tour.graph.edges,
        activeStep,
        activeDeepDive,
        inspectedNode?.id ?? "",
      ),
    [tour.graph.nodes, tour.graph.edges, activeStep, activeDeepDive, inspectedNode?.id],
  );

  useEffect(() => {
    const timer = window.setTimeout(() => {
      try {
        void fitView({ duration: 220, padding: 0.16 });
      } catch {
        // Ignore in headless/jsdom environments
      }
    }, 20);
    return () => window.clearTimeout(timer);
  }, [tour.id, activeStep.id, activeDeepDive?.id, fitView]);

  const legendKeys = ["control", "data", "guard", "blocked", "async"] as const;

  return (
    <div
      className="fc-panel flex h-full flex-col overflow-hidden"
      data-testid="tour-causal-graph"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3.5 py-2">
        <div className="flex items-center gap-2">
          <GitBranch className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
          <span className="text-[12px] font-semibold text-[var(--fc-text)]">
            交互式因果拓扑图
          </span>
          {activeDeepDive ? (
            <span className="fc-pill fc-pill-violet">
              <Sparkles className="h-3 w-3" />
              已合并 {activeDeepDive.extra_nodes.length} 个细节节点
            </span>
          ) : (
            <span className="fc-pill fc-pill-neutral">宏观主干视图</span>
          )}
        </div>
        <span className="text-[11px] text-[var(--fc-text-muted)]">
          点击节点可直跳架构图谱
        </span>
      </div>

      {/* Selected node jump bar */}
      {inspectedNode ? (
        <div
          data-testid="tour-node-jump-bar"
          className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--fc-blue-border)] bg-[var(--fc-blue-bg)] px-3.5 py-2 text-[11.5px]"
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

      <div className="min-h-[420px] flex-1">
        <ReactFlow
          nodes={nodes}
          edges={rfEdges}
          nodeTypes={TOUR_NODE_TYPES}
          fitView
          fitViewOptions={{ padding: 0.16 }}
          minZoom={0.3}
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

      {/* Semantic edge legend */}
      <div className="flex flex-wrap items-center gap-3 border-t border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3.5 py-2 text-[10.5px] text-[var(--fc-text-secondary)]">
        {legendKeys.map((key) => {
          const sem = EDGE_SEMANTICS[key];
          return (
            <span key={key} className="inline-flex items-center gap-1.5">
              <span
                className="inline-block w-4"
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
  onGoToArchitecture,
}: ToursViewProps) {
  const [spotlightTab, setSpotlightTab] = useState<SpotlightTab>("code");
  const [anchorIndex, setAnchorIndex] = useState<number>(0);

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
    return activeStep.deep_dives.find((dd) => dd.id === selectedDetailId) ?? null;
  }, [activeStep, selectedDetailId]);

  // Reset anchor selection when step, deep dive, or code/test tab changes
  useEffect(() => {
    setAnchorIndex(0);
  }, [activeTour?.id, activeStep?.id, activeDeepDive?.id, spotlightTab]);

  // Auto-select tab that actually has refs if switching to a step/deep dive with empty current tab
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
  }, [activeTour, activeStepIndex, activeDeepDive, onSelectStep, onSelectDetail]);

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
            当前仓库 <code className="fc-mono">docs/zh/tours/</code> 目录下暂无已注册的
            Walkthrough Tour 剧本（<code className="fc-mono">tours: []</code>）。
            一旦在 <code className="fc-mono">docs/zh/tours/*.md</code>{" "}
            添加经过 AST 符号校验的导览文档，本剧场将自动呈现宏观主干步骤、按需展开的底层实现分支、动态合并因果图以及 Shiki 高亮真实源码与测试对照。
          </p>
          <div className="mt-5 flex flex-wrap items-center justify-center gap-2.5">
            <span className="fc-pill fc-pill-accent">
              Level 1 宏观主干推演
            </span>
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

  return (
    <div
      className="mx-auto max-w-[1620px] space-y-4 px-4 py-4 sm:px-6"
      data-testid="tours-theater"
    >
      {/* Top Tour Selector Strip */}
      <div className="flex gap-2.5 overflow-x-auto pb-1">
        {tours.map((tour) => {
          const isSelected = tour.id === activeTour.id;
          const deepDiveCount = tour.steps.reduce(
            (sum, st) => sum + st.deep_dives.length,
            0,
          );
          return (
            <button
              key={tour.id}
              type="button"
              onClick={() => onSelectTour(tour.id)}
              data-testid={`tour-card-${tour.id}`}
              className={`fc-card fc-card-interactive min-w-[270px] max-w-[340px] shrink-0 p-3 text-left ${
                isSelected
                  ? "border-[var(--fc-accent)] bg-[var(--fc-accent-bg)]/35"
                  : ""
              }`}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="fc-pill fc-pill-accent text-[10.5px]">
                  {tour.category}
                </span>
                <span className="fc-mono inline-flex items-center gap-1 text-[10.5px] text-[var(--fc-text-muted)]">
                  <Clock className="h-3 w-3" />
                  约 {tour.estimated_minutes} 分钟
                </span>
              </div>
              <div className="mt-1.5 text-[13px] font-semibold text-[var(--fc-text)]">
                {tour.title}
              </div>
              <div className="mt-1 flex items-center gap-1.5 text-[11px] text-[var(--fc-text-muted)]">
                <Terminal className="h-3 w-3 shrink-0 text-[var(--fc-accent)]" />
                <code className="fc-mono truncate">{tour.entry_trigger}</code>
              </div>
              <div className="mt-2 flex items-center gap-2 text-[10.5px] text-[var(--fc-text-secondary)]">
                <span className="fc-pill fc-pill-neutral fc-mono">
                  {tour.steps.length} 主步骤
                </span>
                <span className="fc-pill fc-pill-violet fc-mono">
                  {deepDiveCount} 细节分支
                </span>
              </div>
            </button>
          );
        })}
      </div>

      {/* Synchronized 3-Pane Dual-Granularity Theater */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
        {/* Pane 1: Narrative & Dual-Granularity Controls */}
        <section
          className="fc-panel flex flex-col overflow-hidden xl:col-span-4"
          data-testid="tour-narrative-pane"
        >
          {/* Step Progress & Macro Controls */}
          <div className="border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-4 py-3">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <span className="fc-pill fc-pill-accent fc-mono">
                  步骤 {activeStepIndex + 1} / {totalSteps}
                </span>
                <span className="text-[11px] text-[var(--fc-text-muted)]">
                  ← / → 切换 · Esc 收起细节
                </span>
              </div>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => {
                    if (activeStepIndex > 0) {
                      onSelectStep(activeTour.steps[activeStepIndex - 1].id);
                    }
                  }}
                  disabled={activeStepIndex === 0}
                  aria-label="上一步"
                  className="fc-btn px-2 py-1 text-[11.5px]"
                >
                  <ArrowLeft className="h-3.5 w-3.5" />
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
                  className="fc-btn fc-btn-accent px-2 py-1 text-[11.5px]"
                >
                  <span>下一步</span>
                  <ArrowRight className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>

            {/* Progress bar */}
            <div className="mt-2.5 h-1.5 w-full overflow-hidden rounded-full bg-[var(--fc-surface-muted)]">
              <div
                className="h-full rounded-full bg-[var(--fc-accent)] transition-all duration-200"
                style={{ width: `${progressPct}%` }}
              />
            </div>

            {/* Compact macro step pills */}
            <div className="mt-2.5 flex flex-wrap gap-1.5">
              {activeTour.steps.map((step, idx) => {
                const isCurrent = step.id === activeStep.id;
                return (
                  <button
                    key={step.id}
                    type="button"
                    onClick={() => onSelectStep(step.id)}
                    data-testid={`tour-step-btn-${step.id}`}
                    className={`inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] font-medium transition-colors ${
                      isCurrent
                        ? "border-[var(--fc-accent)] bg-[var(--fc-accent-bg)] text-[var(--fc-accent)]"
                        : "border-[var(--fc-border)] bg-[var(--fc-surface)] text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                    }`}
                  >
                    <span className="fc-mono">{idx + 1}.</span>
                    <span className="max-w-[130px] truncate">{step.title}</span>
                    {step.deep_dives.length > 0 ? (
                      <span
                        title={`${step.deep_dives.length} 个可展开底层实现分支`}
                        className="h-1.5 w-1.5 rounded-full bg-[var(--fc-violet)]"
                      />
                    ) : null}
                  </button>
                );
              })}
            </div>
          </div>

          {/* Active Step Narrative + Deep Dives */}
          <div className="flex-1 space-y-4 overflow-y-auto p-4">
            <div className="space-y-2">
              <h2 className="m-0 text-[15px] font-semibold tracking-tight text-[var(--fc-text)]">
                {activeStepIndex + 1}. {activeStep.title}
              </h2>

              {activeStep.boundary_tags.length > 0 ? (
                <div className="flex flex-wrap gap-1.5">
                  {activeStep.boundary_tags.map((tag) => (
                    <span
                      key={tag}
                      className="fc-pill fc-pill-amber text-[10.5px]"
                    >
                      <Shield className="h-3 w-3" />
                      {tag}
                    </span>
                  ))}
                </div>
              ) : null}
            </div>

            {/* TL;DR Summary */}
            <div className="fc-panel-muted p-3">
              <div className="mb-1 text-[10.5px] font-semibold uppercase tracking-wider text-[var(--fc-accent)]">
                宏观主干（TL;DR）
              </div>
              <SafeMarkdown markdown={activeStep.summary} compact />
            </div>

            {/* Architectural Why */}
            <div className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-3">
              <div className="mb-1 text-[10.5px] font-semibold uppercase tracking-wider text-[var(--fc-emerald)]">
                设计取舍与原因（Why）
              </div>
              <SafeMarkdown markdown={activeStep.why} compact />
            </div>

            {/* Level 2 Expandable Deep-Dive Branches */}
            {activeStep.deep_dives.length > 0 ? (
              <div className="space-y-2.5 pt-1">
                <div className="flex items-center justify-between">
                  <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[var(--fc-violet)]">
                    <Layers className="h-3.5 w-3.5" />
                    底层实现细节分支（按需展开）
                  </span>
                  <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                    {activeStep.deep_dives.length} 个分支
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
                      <div className="flex items-center justify-between gap-2 px-3 py-2.5">
                        <div className="min-w-0">
                          <div className="text-[12.5px] font-semibold text-[var(--fc-text)]">
                            {dd.title}
                          </div>
                          <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10.5px] text-[var(--fc-text-muted)]">
                            {dd.extra_nodes.length > 0 ? (
                              <span className="fc-mono">
                                +{dd.extra_nodes.length} 图节点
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
                              <span>展开底层实现细节</span>
                            </>
                          )}
                        </button>
                      </div>

                      {isExpanded ? (
                        <div
                          data-testid={`deep-dive-body-${dd.id}`}
                          className="border-t border-[var(--fc-violet-border)] bg-[var(--fc-surface)] px-3 py-3"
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

        {/* Pane 2: Interactive Causal Graph */}
        <section className="min-h-[540px] xl:col-span-4">
          <ReactFlowProvider>
            <TourCausalCanvasInner
              tour={activeTour}
              activeStep={activeStep}
              activeDeepDive={activeDeepDive}
              onJumpToModule={onJumpToModule}
            />
          </ReactFlowProvider>
        </section>

        {/* Pane 3: Real Source & Test Spotlight */}
        <section
          className="fc-panel flex flex-col overflow-hidden xl:col-span-4"
          data-testid="tour-spotlight-pane"
        >
          {/* Granularity banner + Code/Test Tabs */}
          <div className="space-y-2.5 border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3.5 py-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              {activeDeepDive ? (
                <span className="fc-pill fc-pill-violet">
                  <Sparkles className="h-3 w-3" />
                  细节分支：{activeDeepDive.title}
                </span>
              ) : (
                <span className="fc-pill fc-pill-accent">
                  <Code2 className="h-3 w-3" />
                  主干步骤源码
                </span>
              )}

              {activeDeepDive ? (
                <button
                  type="button"
                  onClick={() => onSelectDetail("")}
                  className="fc-btn px-2 py-0.5 text-[11px]"
                >
                  返回主干视角
                </button>
              ) : null}
            </div>

            {/* Source vs Test Tab Switcher */}
            <div
              role="tablist"
              aria-label="源码与验证测试切换"
              className="grid grid-cols-2 gap-1 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface)] p-0.5"
            >
              <button
                type="button"
                role="tab"
                aria-selected={spotlightTab === "code"}
                onClick={() => setSpotlightTab("code")}
                data-testid="spotlight-tab-code"
                className={`inline-flex items-center justify-center gap-1.5 rounded-md px-2.5 py-1.5 text-[12px] font-medium transition-colors ${
                  spotlightTab === "code"
                    ? "bg-[var(--fc-accent-bg)] text-[var(--fc-accent)]"
                    : "text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                }`}
              >
                <Code2 className="h-3.5 w-3.5" />
                <span>源码实现 ({activeCodeRefs.length})</span>
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={spotlightTab === "tests"}
                onClick={() => setSpotlightTab("tests")}
                data-testid="spotlight-tab-tests"
                className={`inline-flex items-center justify-center gap-1.5 rounded-md px-2.5 py-1.5 text-[12px] font-medium transition-colors ${
                  spotlightTab === "tests"
                    ? "bg-[var(--fc-emerald-bg)] text-[var(--fc-emerald)]"
                    : "text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                }`}
              >
                <FlaskConical className="h-3.5 w-3.5" />
                <span>验证测试 ({activeTestRefs.length})</span>
              </button>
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
                      className={`fc-pill fc-mono cursor-pointer transition-opacity ${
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

          <div className="flex-1 overflow-y-auto p-3.5">
            {(spotlightTab === "code" && usingFallbackCode) ||
            (spotlightTab === "tests" && usingFallbackTests) ? (
              <div className="mb-2.5 rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface-muted)] px-2.5 py-1.5 text-[11px] text-[var(--fc-text-muted)]">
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
      </div>
    </div>
  );
}
