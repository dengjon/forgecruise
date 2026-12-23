import {
  Activity,
  AlertTriangle,
  ArrowRight,
  Check,
  CheckCircle2,
  Clock,
  Copy,
  Database,
  FastForward,
  GitMerge,
  Layers,
  Lock,
  Pause,
  Play,
  RotateCcw,
  Route,
  ShieldAlert,
  ShieldCheck,
  SkipBack,
  SkipForward,
  Sparkles,
  Terminal,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import type {
  GoldenTrace,
  TourDocument,
  TraceEvent,
  TraceReviewFinding,
  TraceRun,
  TraceSpecGate,
  TraceTimelineStep,
} from "../types/explorer";
import { SafeMarkdown } from "../utils/markdown";

export interface TracePlayerViewProps {
  traces: GoldenTrace[];
  tours: TourDocument[];
  selectedTraceId: string;
  cursor: number | null;
  onSelectTrace: (traceId: string) => void;
  onCursorChange: (cursor: number) => void;
  onJumpToTour: (tourId: string) => void;
  onJumpToModule: (modulePath: string, symbolName?: string) => void;
}

const STEP_KIND_META: Record<
  string,
  { label: string; colorVar: string; bgVar: string; pillClass: string }
> = {
  coding: {
    label: "Coding",
    colorVar: "var(--fc-accent)",
    bgVar: "var(--fc-accent-bg)",
    pillClass: "fc-pill-accent",
  },
  autofix: {
    label: "Auto-Fix",
    colorVar: "var(--fc-violet)",
    bgVar: "var(--fc-violet-bg)",
    pillClass: "fc-pill-violet",
  },
  path_check: {
    label: "Path Guard",
    colorVar: "var(--fc-amber)",
    bgVar: "var(--fc-amber-bg)",
    pillClass: "fc-pill-amber",
  },
  review: {
    label: "Review",
    colorVar: "var(--fc-blue)",
    bgVar: "var(--fc-blue-bg)",
    pillClass: "fc-pill-blue",
  },
  verify: {
    label: "Verify",
    colorVar: "var(--fc-emerald)",
    bgVar: "var(--fc-emerald-bg)",
    pillClass: "fc-pill-emerald",
  },
  pr_sync: {
    label: "PR Sync",
    colorVar: "var(--fc-text-secondary)",
    bgVar: "var(--fc-surface-muted)",
    pillClass: "fc-pill-neutral",
  },
  merge: {
    label: "Merge Queue",
    colorVar: "var(--fc-emerald)",
    bgVar: "var(--fc-emerald-bg)",
    pillClass: "fc-pill-emerald",
  },
};

const DISPOSITION_META: Record<
  string,
  { label: string; pillClass: string }
> = {
  fixed: { label: "fixed · 已修复", pillClass: "fc-pill-emerald" },
  recurred: { label: "recurred · 复发", pillClass: "fc-pill-rose" },
  refuted_by_verifier: {
    label: "refuted_by_verifier · Skeptic 过滤误报",
    pillClass: "fc-pill-blue",
  },
  refuted_by_poc: {
    label: "refuted_by_poc · PoC 未复现降级",
    pillClass: "fc-pill-blue",
  },
  confirmed_by_poc: {
    label: "confirmed_by_poc · PoC 沙箱坐实",
    pillClass: "fc-pill-rose",
  },
  downgraded_out_of_scope: {
    label: "downgraded_out_of_scope · 越界降级",
    pillClass: "fc-pill-amber",
  },
  active: { label: "active · 待收敛阻塞", pillClass: "fc-pill-amber" },
};

const GATE_LABELS: Record<string, string> = {
  spec_review_required: "门控 1 · 前置 Spec 审批",
  path_boundary_violation: "门控 2 · 路径边界越界拦截",
  circuit_breaker_tripped: "门控 3 · 自动修复熔断",
  awaiting_pr_approval: "门控 4 · 受保护分支 PR 审批",
};

const TRACE_SOURCE_LINKS: Record<
  string,
  Array<{ label: string; modulePath: string; symbol?: string }>
> = {
  "trace-zero-touch-lifecycle": [
    {
      label: "WorkflowEngine.tick",
      modulePath: "forgecruise/engine.py",
      symbol: "WorkflowEngine.tick",
    },
    {
      label: "LessonInjector.select_for_coding",
      modulePath: "forgecruise/harness/lessons.py",
      symbol: "LessonInjector.select_for_coding",
    },
    {
      label: "AgentRunner.run_review",
      modulePath: "forgecruise/ports.py",
      symbol: "AgentRunner.run_review",
    },
  ],
  "trace-review-convergence-poc": [
    {
      label: "ReviewOrchestrator",
      modulePath: "forgecruise/review.py",
      symbol: "ReviewOrchestrator",
    },
    {
      label: "classify_poc_execution",
      modulePath: "forgecruise/review.py",
      symbol: "classify_poc_execution",
    },
    {
      label: "apply_poc_outcome",
      modulePath: "forgecruise/review.py",
      symbol: "apply_poc_outcome",
    },
  ],
  "trace-concurrent-merge-queue": [
    {
      label: "ConcurrentScheduler",
      modulePath: "forgecruise/scheduler.py",
      symbol: "ConcurrentScheduler",
    },
    {
      label: "find_path_overlap_conflict",
      modulePath: "forgecruise/engine.py",
      symbol: "WorkflowEngine.find_path_overlap_conflict",
    },
    {
      label: "paths_may_overlap",
      modulePath: "forgecruise/workspace.py",
      symbol: "paths_may_overlap",
    },
  ],
  "trace-human-gates": [
    {
      label: "evaluate_path_boundaries",
      modulePath: "forgecruise/workspace.py",
      symbol: "evaluate_path_boundaries",
    },
    {
      label: "WorkflowEngine.approve_pr",
      modulePath: "forgecruise/engine.py",
      symbol: "WorkflowEngine.approve_pr",
    },
    {
      label: "WorkflowEngine.tick",
      modulePath: "forgecruise/engine.py",
      symbol: "WorkflowEngine.tick",
    },
  ],
};

interface SwimlaneTrack {
  specId: string;
  title: string;
  targetBranch: string;
  run: TraceRun | null;
  gate: TraceSpecGate | null;
  steps: TraceTimelineStep[];
  deferredEvent: TraceEvent | null;
  mergeQueuedEvent: TraceEvent | null;
  mergeReverifiedEvent: TraceEvent | null;
}

function getDispositionMeta(disposition: string) {
  return (
    DISPOSITION_META[disposition] ?? {
      label: disposition,
      pillClass: "fc-pill-neutral",
    }
  );
}

function computeDisplayDisposition(
  finding: TraceReviewFinding,
  allFindings: TraceReviewFinding[],
): string {
  if (finding.disposition !== "active") {
    return finding.disposition;
  }
  const earlierSameTitle = allFindings.some(
    (other) =>
      other.spec_id === finding.spec_id &&
      other.round_num < finding.round_num &&
      other.title === finding.title &&
      other.file_path === finding.file_path,
  );
  if (earlierSameTitle) {
    return "recurred";
  }
  return finding.disposition;
}

export function TracePlayerView({
  traces,
  tours,
  selectedTraceId,
  cursor,
  onSelectTrace,
  onCursorChange,
  onJumpToTour,
  onJumpToModule,
}: TracePlayerViewProps) {
  const [isPlaying, setIsPlaying] = useState(false);
  const [speed, setSpeed] = useState<1 | 2>(1);
  const [selectedStepId, setSelectedStepId] = useState<string>("");
  const [copiedCli, setCopiedCli] = useState<string | null>(null);
  const [expandedPocId, setExpandedPocId] = useState<string>("");

  const activeTrace = useMemo(() => {
    if (traces.length === 0) return null;
    return traces.find((t) => t.id === selectedTraceId) ?? traces[0];
  }, [traces, selectedTraceId]);

  const events = activeTrace?.events ?? [];
  const maxCursor = Math.max(0, events.length - 1);
  const safeCursor =
    events.length === 0
      ? 0
      : cursor === null
        ? maxCursor
        : Math.max(0, Math.min(maxCursor, cursor));

  const currentEvent = events[safeCursor] ?? null;
  const playheadMs = currentEvent
    ? currentEvent.offset_ms
    : (activeTrace?.total_duration_ms ?? 0);
  const totalDurationMs = Math.max(1, activeTrace?.total_duration_ms ?? 1);
  const playheadPct = Math.min(
    100,
    Math.max(0, (playheadMs / totalDurationMs) * 100),
  );

  // Stop playback when switching trace
  useEffect(() => {
    setIsPlaying(false);
    setSelectedStepId("");
    setExpandedPocId("");
  }, [activeTrace?.id]);

  // Playback timer
  useEffect(() => {
    if (!isPlaying || events.length <= 1) return;
    const intervalMs = speed === 2 ? 320 : 650;
    const timer = window.setInterval(() => {
      if (safeCursor >= maxCursor) {
        setIsPlaying(false);
      } else {
        onCursorChange(safeCursor + 1);
      }
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [isPlaying, speed, safeCursor, maxCursor, events.length, onCursorChange]);

  const visibleEvents = useMemo(
    () => (events.length > 0 ? events.slice(0, safeCursor + 1) : []),
    [events, safeCursor],
  );

  const swimlanes = useMemo<SwimlaneTrack[]>(() => {
    if (!activeTrace) return [];
    const gateBySpec = new Map(
      activeTrace.spec_gates.map((g) => [g.spec_id, g]),
    );
    const runBySpec = new Map(activeTrace.runs.map((r) => [r.spec_id, r]));

    const orderedSpecIds: string[] = [];
    for (const gate of activeTrace.spec_gates) {
      if (!orderedSpecIds.includes(gate.spec_id)) {
        orderedSpecIds.push(gate.spec_id);
      }
    }
    for (const run of activeTrace.runs) {
      if (!orderedSpecIds.includes(run.spec_id)) {
        orderedSpecIds.push(run.spec_id);
      }
    }

    return orderedSpecIds.map((specId) => {
      const run = runBySpec.get(specId) ?? null;
      const gate = gateBySpec.get(specId) ?? null;
      const steps = activeTrace.timeline_steps
        .filter((s) => s.spec_id === specId)
        .sort((a, b) => a.offset_ms - b.offset_ms);
      const deferredEvent =
        activeTrace.events.find(
          (e) => e.spec_id === specId && e.event_type === "scheduler.deferred",
        ) ?? null;
      const mergeQueuedEvent =
        activeTrace.events.find(
          (e) => e.spec_id === specId && e.event_type === "run.merge_queued",
        ) ?? null;
      const mergeReverifiedEvent =
        activeTrace.events.find(
          (e) =>
            e.spec_id === specId && e.event_type === "run.merge_reverified",
        ) ?? null;

      return {
        specId,
        title: gate?.title ?? run?.branch_name ?? specId,
        targetBranch: gate?.target_branch ?? run?.target_branch ?? "main",
        run,
        gate,
        steps,
        deferredEvent,
        mergeQueuedEvent,
        mergeReverifiedEvent,
      };
    });
  }, [activeTrace]);

  const inspectedStep = useMemo(() => {
    if (!activeTrace || activeTrace.timeline_steps.length === 0) return null;
    if (selectedStepId) {
      const exact = activeTrace.timeline_steps.find(
        (s) => s.id === selectedStepId,
      );
      if (exact) return exact;
    }
    // Otherwise pick the latest step started at or before playheadMs
    const started = activeTrace.timeline_steps.filter(
      (s) => s.offset_ms <= playheadMs,
    );
    return started[started.length - 1] ?? activeTrace.timeline_steps[0];
  }, [activeTrace, selectedStepId, playheadMs]);

  const epistemicSummary = useMemo(() => {
    if (!activeTrace) {
      return {
        codingSteps: [] as TraceTimelineStep[],
        reviewSteps: [] as TraceTimelineStep[],
        codingLessons: [] as string[],
        reviewLessonsCount: 0,
      };
    }
    const codingSteps = activeTrace.timeline_steps.filter(
      (s) => s.kind === "coding" || s.kind === "autofix",
    );
    const reviewSteps = activeTrace.timeline_steps.filter(
      (s) => s.kind === "review",
    );
    const codingLessons = Array.from(
      new Set(codingSteps.flatMap((s) => s.lessons_injected)),
    );
    const reviewLessonsCount = reviewSteps.reduce(
      (sum, s) => sum + s.lessons_injected.length,
      0,
    );
    return {
      codingSteps,
      reviewSteps,
      codingLessons,
      reviewLessonsCount,
    };
  }, [activeTrace]);

  const findingsByRound = useMemo(() => {
    if (!activeTrace) return [];
    const grouped = new Map<
      string,
      { specId: string; roundNum: number; findings: TraceReviewFinding[] }
    >();
    for (const finding of activeTrace.review_findings) {
      const key = `${finding.spec_id}#${finding.round_num}`;
      const existing = grouped.get(key) ?? {
        specId: finding.spec_id,
        roundNum: finding.round_num,
        findings: [],
      };
      existing.findings.push(finding);
      grouped.set(key, existing);
    }
    return Array.from(grouped.values()).sort(
      (a, b) =>
        a.specId.localeCompare(b.specId) || a.roundNum - b.roundNum,
    );
  }, [activeTrace]);

  const activeGates = useMemo(() => {
    if (!activeTrace) return [];
    return activeTrace.spec_gates.filter((g) => g.active_gate !== null);
  }, [activeTrace]);

  const relatedTours = useMemo(() => {
    if (!activeTrace) return [];
    return tours.filter((tour) => tour.related_trace_id === activeTrace.id);
  }, [tours, activeTrace]);

  const sourceAnchors = useMemo(() => {
    if (!activeTrace) return [];
    return (
      TRACE_SOURCE_LINKS[activeTrace.id] ?? [
        {
          label: "WorkflowEngine.tick",
          modulePath: "forgecruise/engine.py",
          symbol: "WorkflowEngine.tick",
        },
      ]
    );
  }, [activeTrace]);

  const handleCopyCli = async (cli: string) => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(cli);
      }
      setCopiedCli(cli);
      window.setTimeout(() => setCopiedCli(null), 1600);
    } catch {
      setCopiedCli(null);
    }
  };

  const handleTogglePlay = () => {
    if (events.length <= 1) return;
    if (isPlaying) {
      setIsPlaying(false);
    } else {
      if (safeCursor >= maxCursor) {
        onCursorChange(0);
      }
      setIsPlaying(true);
    }
  };

  if (!activeTrace) {
    return (
      <div
        className="mx-auto max-w-[960px] px-4 py-12 text-center"
        data-testid="trace-player-empty"
      >
        <div className="fc-panel p-8">
          <Activity className="mx-auto h-7 w-7 text-[var(--fc-text-muted)]" />
          <h2 className="mt-3 text-base font-semibold text-[var(--fc-text)]">
            暂无可回放的控制面轨迹
          </h2>
          <p className="mt-1 text-[12.5px] text-[var(--fc-text-secondary)]">
            请运行 <code className="fc-mono">npm run extract</code> 生成真实 Golden Traces。
          </p>
        </div>
      </div>
    );
  }

  return (
    <div
      className="mx-auto max-w-[1520px] space-y-4 px-4 py-4 sm:px-6"
      data-testid="trace-player-view"
    >
      {/* Scenario Switcher */}
      <section className="fc-panel p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Activity className="h-4 w-4 text-[var(--fc-amber)]" />
            <h1 className="m-0 text-[15px] font-semibold text-[var(--fc-text)]">
              真实执行轨迹时间旅行回放器（Golden Traces）
            </h1>
            <span className="fc-pill fc-pill-emerald text-[10.5px]">
              真实 WorkflowEngine + SQLite WAL 录制
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            {relatedTours.map((tour) => (
              <button
                key={tour.id}
                type="button"
                data-testid={`trace-jump-tour-${tour.id}`}
                onClick={() => onJumpToTour(tour.id)}
                className="fc-btn fc-btn-accent px-2.5 py-1 text-[11.5px]"
              >
                <Route className="h-3.5 w-3.5" />
                <span>对应实现链路：{tour.title.slice(0, 18)}…</span>
                <ArrowRight className="h-3 w-3" />
              </button>
            ))}
          </div>
        </div>

        <div
          className="grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-4"
          role="tablist"
          aria-label="Golden Trace 场景切换"
        >
          {traces.map((trace, idx) => {
            const active = trace.id === activeTrace.id;
            return (
              <button
                key={trace.id}
                type="button"
                role="tab"
                aria-selected={active}
                data-testid={`trace-selector-${trace.id}`}
                onClick={() => onSelectTrace(trace.id)}
                className={`fc-card cursor-pointer p-3 text-left transition-all ${
                  active
                    ? "border-[var(--fc-accent)] bg-[var(--fc-accent-bg)]/45 ring-1 ring-[var(--fc-accent-border)]"
                    : "hover:border-[var(--fc-border-strong)]"
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <span
                    className={`fc-pill fc-mono text-[10px] ${
                      active ? "fc-pill-accent" : "fc-pill-neutral"
                    }`}
                  >
                    Trace #{idx + 1}
                  </span>
                  <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                    {trace.total_duration_ms}ms · {trace.events.length} 事件
                  </span>
                </div>
                <div className="mt-1.5 text-[12.5px] font-semibold leading-snug text-[var(--fc-text)]">
                  {trace.title_zh}
                </div>
                <div className="mt-1 truncate text-[11px] text-[var(--fc-text-secondary)]">
                  {trace.subtitle_zh}
                </div>
              </button>
            );
          })}
        </div>

        <p className="m-0 mt-3 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3.5 py-2.5 text-[12px] text-[var(--fc-text-secondary)]">
          <strong className="text-[var(--fc-text)]">场景实录：</strong>
          {activeTrace.scenario_summary_zh}
        </p>
      </section>

      {/* Time-Travel Transport Controls */}
      <section
        className="fc-panel flex flex-col gap-3 p-4 lg:flex-row lg:items-center lg:justify-between"
        data-testid="trace-controls"
      >
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={handleTogglePlay}
            disabled={events.length <= 1}
            data-testid="trace-play-pause"
            className="fc-btn fc-btn-accent px-3 py-1.5 text-[12px]"
          >
            {isPlaying ? (
              <>
                <Pause className="h-3.5 w-3.5" />
                <span>暂停</span>
              </>
            ) : (
              <>
                <Play className="h-3.5 w-3.5" />
                <span>播放</span>
              </>
            )}
          </button>

          <button
            type="button"
            onClick={() => {
              setIsPlaying(false);
              onCursorChange(Math.max(0, safeCursor - 1));
            }}
            disabled={safeCursor <= 0}
            data-testid="trace-step-prev"
            aria-label="上一步事件"
            className="fc-btn px-2.5 py-1.5 text-[12px]"
          >
            <SkipBack className="h-3.5 w-3.5" />
            <span>上一步</span>
          </button>

          <button
            type="button"
            onClick={() => {
              setIsPlaying(false);
              onCursorChange(Math.min(maxCursor, safeCursor + 1));
            }}
            disabled={safeCursor >= maxCursor}
            data-testid="trace-step-next"
            aria-label="下一步事件"
            className="fc-btn px-2.5 py-1.5 text-[12px]"
          >
            <span>下一步</span>
            <SkipForward className="h-3.5 w-3.5" />
          </button>

          <button
            type="button"
            onClick={() => {
              setIsPlaying(false);
              onCursorChange(0);
            }}
            disabled={events.length === 0}
            data-testid="trace-reset"
            className="fc-btn px-2.5 py-1.5 text-[12px]"
          >
            <RotateCcw className="h-3.5 w-3.5" />
            <span>重置</span>
          </button>

          <div
            className="inline-flex items-center rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-0.5"
            role="group"
            aria-label="回放倍速"
          >
            {([1, 2] as const).map((rate) => (
              <button
                key={rate}
                type="button"
                data-testid={`trace-speed-${rate}x`}
                onClick={() => setSpeed(rate)}
                className={`inline-flex cursor-pointer items-center gap-1 rounded px-2 py-1 text-[11px] font-medium ${
                  speed === rate
                    ? "bg-[var(--fc-surface)] text-[var(--fc-accent)] shadow-xs"
                    : "bg-transparent text-[var(--fc-text-secondary)]"
                }`}
              >
                <FastForward className="h-3 w-3" />
                {rate}x
              </button>
            ))}
          </div>
        </div>

        {/* Scrubber */}
        <div className="flex flex-1 flex-wrap items-center gap-3 lg:max-w-xl">
          <input
            type="range"
            min={0}
            max={maxCursor}
            value={safeCursor}
            disabled={events.length <= 1}
            aria-label="轨迹时间轴滑块"
            data-testid="trace-scrubber"
            onChange={(e) => {
              setIsPlaying(false);
              onCursorChange(Number.parseInt(e.target.value, 10) || 0);
            }}
            className="h-2 flex-1 cursor-pointer accent-[var(--fc-accent)]"
          />
          <div className="flex shrink-0 items-center gap-2">
            <span
              className="fc-pill fc-pill-accent fc-mono"
              data-testid="trace-cursor-badge"
            >
              事件 {events.length > 0 ? safeCursor + 1 : 0} / {events.length}
            </span>
            <span className="fc-pill fc-pill-neutral fc-mono">
              <Clock className="h-3 w-3" />
              {playheadMs}ms / {activeTrace.total_duration_ms}ms
            </span>
          </div>
        </div>
      </section>

      {/* Concurrent Swimlane Gantt Timeline */}
      <section className="fc-panel p-4" data-testid="trace-swimlane-gantt">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Layers className="h-4 w-4 text-[var(--fc-accent)]" />
            <h2 className="m-0 text-[13.5px] font-semibold text-[var(--fc-text)]">
              并发泳道时间轴（Concurrent Swimlane Gantt）
            </h2>
            <span className="fc-pill fc-pill-neutral fc-mono">
              {swimlanes.length} 条 Spec 泳道
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-1.5 text-[10.5px]">
            <span className="fc-pill fc-pill-accent">Coding</span>
            <span className="fc-pill fc-pill-amber">Path Guard / Defer</span>
            <span className="fc-pill fc-pill-blue">Review (0 Lessons)</span>
            <span className="fc-pill fc-pill-violet">Auto-Fix</span>
            <span className="fc-pill fc-pill-emerald">Verify / Merge Queue</span>
            <span className="fc-pill fc-pill-rose">Needs You Gate</span>
          </div>
        </div>

        <div className="space-y-2.5">
          {swimlanes.map((lane) => {
            const deferStartMs = lane.deferredEvent?.offset_ms ?? null;
            const runStartMs = lane.run?.offset_ms ?? null;
            const hasDeferWindow =
              deferStartMs !== null &&
              runStartMs !== null &&
              runStartMs > deferStartMs;
            const activeGateName =
              lane.gate?.active_gate ?? lane.run?.needs_human_gate ?? null;
            const gateReached =
              activeGateName !== null &&
              (lane.run === null || playheadMs >= lane.run.end_offset_ms - 15);

            return (
              <div
                key={lane.specId}
                data-testid={`swimlane-row-${lane.specId}`}
                className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-3"
              >
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="fc-pill fc-pill-accent fc-mono font-semibold">
                      {lane.specId}
                    </span>
                    <span className="text-[12px] font-medium text-[var(--fc-text)]">
                      {lane.title}
                    </span>
                    <span className="fc-pill fc-pill-neutral fc-mono text-[10px]">
                      → {lane.targetBranch}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {lane.deferredEvent ? (
                      <span
                        className="fc-pill fc-pill-amber text-[10px]"
                        data-testid={`swimlane-defer-badge-${lane.specId}`}
                      >
                        path_overlap_policy: defer 等待避让
                      </span>
                    ) : null}
                    {lane.mergeReverifiedEvent ? (
                      <span className="fc-pill fc-pill-emerald text-[10px]">
                        <GitMerge className="h-3 w-3" />
                        Trial-Merge Re-Verified
                      </span>
                    ) : lane.mergeQueuedEvent ? (
                      <span className="fc-pill fc-pill-blue text-[10px]">
                        <GitMerge className="h-3 w-3" />
                        Merge Queue 串行合入
                      </span>
                    ) : null}
                    {activeGateName ? (
                      <span
                        className={`fc-pill text-[10px] ${
                          gateReached ? "fc-pill-rose" : "fc-pill-neutral"
                        }`}
                      >
                        <ShieldAlert className="h-3 w-3" />
                        {activeGateName}
                      </span>
                    ) : lane.run?.phase === "merged" ? (
                      <span className="fc-pill fc-pill-emerald text-[10px]">
                        <CheckCircle2 className="h-3 w-3" />
                        merged
                      </span>
                    ) : null}
                  </div>
                </div>

                {/* Gantt Track Bar */}
                <div className="relative h-9 w-full overflow-hidden rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)]">
                  {/* Vertical Playhead Cursor */}
                  <div
                    aria-hidden="true"
                    className="pointer-events-none absolute bottom-0 top-0 z-20 w-0.5 bg-[var(--fc-rose)]"
                    style={{ left: `${playheadPct}%` }}
                  />

                  {/* Deferred Waiting Window */}
                  {hasDeferWindow && deferStartMs !== null && runStartMs !== null ? (
                    <div
                      data-testid={`swimlane-defer-bar-${lane.specId}`}
                      title={`path_overlap_policy=defer 等待窗口 (${deferStartMs}ms - ${runStartMs}ms)`}
                      style={{
                        left: `${(deferStartMs / totalDurationMs) * 100}%`,
                        width: `${Math.max(
                          3,
                          ((runStartMs - deferStartMs) / totalDurationMs) * 100,
                        )}%`,
                        backgroundImage:
                          "repeating-linear-gradient(45deg, var(--fc-amber-bg), var(--fc-amber-bg) 6px, transparent 6px, transparent 12px)",
                        borderColor: "var(--fc-amber-border)",
                      }}
                      className="absolute bottom-1 top-1 flex items-center justify-center overflow-hidden rounded border border-dashed px-1 text-[10px] font-medium text-[var(--fc-amber)]"
                    >
                      <span className="truncate">defer 等待避让</span>
                    </div>
                  ) : null}

                  {/* Pre-run Spec Review Gate Banner (e.g. FEAT-001) */}
                  {lane.steps.length === 0 && activeGateName ? (
                    <div className="flex h-full items-center gap-2 px-3 text-[11px] text-[var(--fc-rose)]">
                      <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                      <span className="truncate font-medium">
                        {GATE_LABELS[activeGateName] ?? activeGateName}：
                        {lane.gate?.gate_reason || "尚未启动 Worktree，等待人工审批"}
                      </span>
                    </div>
                  ) : null}

                  {/* Timeline Step Segments */}
                  {lane.steps.map((step) => {
                    const meta = STEP_KIND_META[step.kind] ?? {
                      label: step.kind,
                      colorVar: "var(--fc-accent)",
                      bgVar: "var(--fc-surface-muted)",
                      pillClass: "fc-pill-neutral",
                    };
                    const leftPct = (step.offset_ms / totalDurationMs) * 100;
                    const widthPct = Math.max(
                      2.4,
                      ((Math.max(1, step.end_offset_ms - step.offset_ms)) /
                        totalDurationMs) *
                        100,
                    );
                    const isFailed = step.status === "failed";
                    const isReached = step.offset_ms <= playheadMs;
                    const isInspected = inspectedStep?.id === step.id;

                    return (
                      <button
                        key={step.id}
                        type="button"
                        data-testid={`swimlane-step-${step.id}`}
                        onClick={() => setSelectedStepId(step.id)}
                        title={`${lane.specId} · ${meta.label} (R${step.round_num}, ${step.offset_ms}-${step.end_offset_ms}ms): ${step.summary}`}
                        style={{
                          left: `${leftPct}%`,
                          width: `${widthPct}%`,
                          backgroundColor: isFailed
                            ? "var(--fc-rose-bg)"
                            : meta.bgVar,
                          borderColor: isInspected
                            ? "var(--fc-text)"
                            : isFailed
                              ? "var(--fc-rose)"
                              : meta.colorVar,
                          color: isFailed ? "var(--fc-rose)" : meta.colorVar,
                          opacity: isReached ? 1 : 0.32,
                        }}
                        className="absolute bottom-1 top-1 z-10 flex cursor-pointer items-center justify-center overflow-hidden rounded border px-1 text-[10px] font-semibold transition-opacity hover:opacity-100"
                      >
                        <span className="truncate">
                          {meta.label}
                          {step.round_num > 0 ? ` R${step.round_num}` : ""}
                        </span>
                      </button>
                    );
                  })}
                </div>
              </div>
            );
          })}
        </div>

        {/* Selected Step Inspector Strip */}
        {inspectedStep ? (
          <div
            className="mt-3 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-muted)] p-3"
            data-testid="trace-step-inspector"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="fc-pill fc-pill-accent fc-mono">
                  {inspectedStep.spec_id}
                </span>
                <span
                  className={`fc-pill ${
                    STEP_KIND_META[inspectedStep.kind]?.pillClass ??
                    "fc-pill-neutral"
                  }`}
                >
                  {STEP_KIND_META[inspectedStep.kind]?.label ??
                    inspectedStep.kind}
                </span>
                <span className="fc-pill fc-pill-neutral fc-mono">
                  Round {inspectedStep.round_num} · {inspectedStep.offset_ms}ms
                  –{inspectedStep.end_offset_ms}ms ({inspectedStep.duration_ms}
                  ms)
                </span>
                <span
                  className={`fc-pill ${
                    inspectedStep.status === "failed"
                      ? "fc-pill-rose"
                      : "fc-pill-emerald"
                  }`}
                >
                  {inspectedStep.status}
                </span>
              </div>
              <span
                className={`fc-pill fc-mono text-[10.5px] ${
                  inspectedStep.kind === "review"
                    ? "fc-pill-emerald"
                    : inspectedStep.lessons_injected.length > 0
                      ? "fc-pill-accent"
                      : "fc-pill-neutral"
                }`}
              >
                lessons_injected:{" "}
                {inspectedStep.lessons_injected.length > 0
                  ? `[${inspectedStep.lessons_injected.join(", ")}]`
                  : "[]"}
              </span>
            </div>
            <div className="mt-1.5 text-[12px] text-[var(--fc-text)]">
              {inspectedStep.summary}
            </div>
            {inspectedStep.output_excerpt ? (
              <pre className="fc-mono mt-2 max-h-28 overflow-auto rounded border border-[var(--fc-border)] bg-[var(--fc-code-bg)] p-2 text-[11px] text-[var(--fc-text-secondary)]">
                {inspectedStep.output_excerpt}
              </pre>
            ) : null}
          </div>
        ) : null}
      </section>

      {/* Bottom 2-Column Precision Grid: Review Convergence & Epistemic Proof + WAL Event Ledger */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
        {/* Left: Epistemic Proof & Review Convergence Panel */}
        <section className="space-y-4 xl:col-span-6">
          {/* Epistemic Isolation Proof */}
          <div
            className="fc-panel p-4"
            data-testid="trace-epistemic-proof"
          >
            <div className="mb-2.5 flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Lock className="h-4 w-4 text-[var(--fc-emerald)]" />
                <h2 className="m-0 text-[13.5px] font-semibold text-[var(--fc-text)]">
                  认识论隔离实时校验（Epistemic Isolation Proof）
                </h2>
              </div>
              <span className="fc-pill fc-pill-emerald fc-mono">
                {epistemicSummary.reviewLessonsCount === 0
                  ? "PASS · Review 0 Lessons"
                  : "VIOLATION"}
              </span>
            </div>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              <div className="fc-panel-muted p-3">
                <div className="text-[11px] font-semibold text-[var(--fc-text-muted)]">
                  编码 / 自动修复阶段（{epistemicSummary.codingSteps.length} 步）
                </div>
                <div className="fc-mono mt-1.5 text-[12px] font-semibold text-[var(--fc-text)]">
                  lessons_injected:{" "}
                  {epistemicSummary.codingLessons.length > 0
                    ? `[${epistemicSummary.codingLessons.join(", ")}]`
                    : "[]"}
                </div>
                <p className="m-0 mt-1 text-[11px] text-[var(--fc-text-secondary)]">
                  仅对已激活（active）且路径作用域匹配的经验注入编码提示词。
                </p>
              </div>
              <div className="fc-boundary-wall bg-[var(--fc-emerald-bg)]/45 p-3">
                <div className="text-[11px] font-semibold text-[var(--fc-emerald)]">
                  独立审查阶段（{epistemicSummary.reviewSteps.length} 步）
                </div>
                <div className="fc-mono mt-1.5 text-[12px] font-semibold text-[var(--fc-emerald)]">
                  lessons_injected: []
                </div>
                <p className="m-0 mt-1 text-[11px] text-[var(--fc-text-secondary)]">
                  所有独立审查步骤严格保持零经验注入，彻底隔离编码器提示词盲区。
                </p>
              </div>
            </div>
          </div>

          {/* Round-by-Round Review Convergence Diff */}
          <div
            className="fc-panel p-4"
            data-testid="trace-review-convergence"
          >
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Sparkles className="h-4 w-4 text-[var(--fc-blue)]" />
                <h2 className="m-0 text-[13.5px] font-semibold text-[var(--fc-text)]">
                  轮次审查收敛差分（Review Findings Convergence）
                </h2>
              </div>
              <span className="fc-pill fc-pill-neutral fc-mono">
                共 {activeTrace.review_findings.length} 条记录
              </span>
            </div>

            {findingsByRound.length === 0 ? (
              <div className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-4 text-[12px] text-[var(--fc-text-secondary)]">
                <div className="flex items-center gap-2 font-medium text-[var(--fc-emerald)]">
                  <ShieldCheck className="h-4 w-4" />
                  <span>首轮独立审查零阻塞发现，直接进入确定性验证与合入队列。</span>
                </div>
              </div>
            ) : (
              <div className="space-y-3">
                {/* Round count summary bar */}
                <div className="flex flex-wrap items-center gap-2">
                  {findingsByRound.map((group) => (
                    <span
                      key={`${group.specId}-r${group.roundNum}`}
                      className="fc-pill fc-pill-blue fc-mono"
                    >
                      {group.specId} · Round {group.roundNum}:{" "}
                      {group.findings.length} 条发现
                    </span>
                  ))}
                </div>

                {findingsByRound.map((group) => (
                  <div
                    key={`group-${group.specId}-${group.roundNum}`}
                    className="space-y-2 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-3"
                  >
                    <div className="flex items-center justify-between">
                      <span className="fc-mono text-[11.5px] font-semibold text-[var(--fc-text)]">
                        {group.specId} · Review Round {group.roundNum}
                      </span>
                      <span className="text-[11px] text-[var(--fc-text-muted)]">
                        {group.findings.length} finding(s)
                      </span>
                    </div>

                    {group.findings.map((finding) => {
                      const effectiveDisposition = computeDisplayDisposition(
                        finding,
                        activeTrace.review_findings,
                      );
                      const dispMeta = getDispositionMeta(effectiveDisposition);
                      const isPocExpanded = expandedPocId === finding.id;

                      return (
                        <div
                          key={finding.id}
                          data-testid={`trace-finding-${finding.id}`}
                          className="rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] p-2.5"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-1.5">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span
                                className={`fc-pill fc-mono text-[10px] ${
                                  finding.severity === "blocker" ||
                                  finding.severity === "major"
                                    ? "fc-pill-rose"
                                    : "fc-pill-neutral"
                                }`}
                              >
                                {finding.original_severity
                                  ? `${finding.original_severity} → ${finding.severity}`
                                  : finding.severity}
                              </span>
                              <span className="fc-pill fc-pill-neutral fc-mono text-[10px]">
                                {finding.category}
                              </span>
                              <span
                                className={`fc-pill text-[10px] ${dispMeta.pillClass}`}
                              >
                                {dispMeta.label}
                              </span>
                              {finding.poc_status ? (
                                <span
                                  className={`fc-pill fc-mono text-[10px] ${
                                    finding.poc_status === "confirmed"
                                      ? "fc-pill-rose"
                                      : "fc-pill-blue"
                                  }`}
                                >
                                  poc: {finding.poc_status}
                                </span>
                              ) : null}
                            </div>
                            <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                              {finding.file_path}
                              {finding.line ? `:${finding.line}` : ""}
                            </span>
                          </div>

                          <div className="mt-1.5 text-[12px] font-semibold text-[var(--fc-text)]">
                            {finding.title}
                          </div>
                          {finding.disposition_reason ? (
                            <p className="m-0 mt-1 text-[11.5px] text-[var(--fc-text-secondary)]">
                              {finding.disposition_reason}
                            </p>
                          ) : null}

                          {finding.poc_test_excerpt ? (
                            <div className="mt-2">
                              <button
                                type="button"
                                data-testid={`toggle-poc-excerpt-${finding.id}`}
                                onClick={() =>
                                  setExpandedPocId(
                                    isPocExpanded ? "" : finding.id,
                                  )
                                }
                                className="fc-btn px-2 py-1 text-[11px]"
                              >
                                <Terminal className="h-3 w-3 text-[var(--fc-rose)]" />
                                <span>
                                  {isPocExpanded
                                    ? "收起临时沙箱 PoC 复现摘录"
                                    : "查看临时沙箱 PoC 复现摘录"}
                                </span>
                              </button>
                              {isPocExpanded ? (
                                <div className="mt-2 rounded-md border border-[var(--fc-border)] bg-[var(--fc-code-bg)] p-2.5 text-[11.5px]">
                                  <SafeMarkdown
                                    markdown={finding.poc_test_excerpt}
                                  />
                                </div>
                              ) : null}
                            </div>
                          ) : null}
                        </div>
                      );
                    })}
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* Active Human Gates & Recovery CLI Action Bar */}
          {activeGates.length > 0 ? (
            <div
              className="fc-panel border-[var(--fc-rose-border)] p-4"
              data-testid="trace-gates-action-bar"
            >
              <div className="mb-2.5 flex items-center gap-2">
                <ShieldAlert className="h-4 w-4 text-[var(--fc-rose)]" />
                <h2 className="m-0 text-[13.5px] font-semibold text-[var(--fc-text)]">
                  Needs You 门控恢复指令（只读 CLI 引导）
                </h2>
              </div>
              <div className="space-y-2">
                {activeGates.map((gate) => (
                  <div
                    key={`${gate.spec_id}-${gate.active_gate}`}
                    data-testid={`trace-gate-card-${gate.active_gate}`}
                    className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-3"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="fc-pill fc-pill-rose fc-mono">
                          {gate.spec_id}
                        </span>
                        <span className="text-[12px] font-semibold text-[var(--fc-text)]">
                          {GATE_LABELS[gate.active_gate ?? ""] ??
                            gate.active_gate}
                        </span>
                      </div>
                      <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                        → {gate.target_branch}
                      </span>
                    </div>
                    {gate.gate_reason ? (
                      <p className="m-0 mt-1 text-[11.5px] text-[var(--fc-text-secondary)]">
                        {gate.gate_reason}
                      </p>
                    ) : null}
                    {gate.suggested_cli ? (
                      <div className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-md border border-[var(--fc-border)] bg-[var(--fc-code-bg)] px-2.5 py-1.5">
                        <code className="fc-mono text-[11.5px] font-medium text-[var(--fc-accent)]">
                          {gate.suggested_cli}
                        </code>
                        <button
                          type="button"
                          onClick={() =>
                            void handleCopyCli(gate.suggested_cli ?? "")
                          }
                          className="fc-btn px-2 py-0.5 text-[11px]"
                        >
                          {copiedCli === gate.suggested_cli ? (
                            <>
                              <Check className="h-3 w-3 text-[var(--fc-emerald)]" />
                              <span>已复制</span>
                            </>
                          ) : (
                            <>
                              <Copy className="h-3 w-3" />
                              <span>复制 CLI</span>
                            </>
                          )}
                        </button>
                      </div>
                    ) : null}
                  </div>
                ))}
              </div>
            </div>
          ) : null}
        </section>

        {/* Right: Synchronized SQLite WAL Event Ledger & Source Deep Links */}
        <section className="space-y-4 xl:col-span-6">
          <div className="fc-panel p-4" data-testid="trace-wal-ledger">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Database className="h-4 w-4 text-[var(--fc-accent)]" />
                <h2 className="m-0 text-[13.5px] font-semibold text-[var(--fc-text)]">
                  同步 SQLite WAL 事件账本（单调递增）
                </h2>
              </div>
              <span className="fc-pill fc-pill-neutral fc-mono">
                已显示 {visibleEvents.length} / {events.length} 条
              </span>
            </div>

            {visibleEvents.length === 0 ? (
              <div className="py-6 text-center text-[12px] text-[var(--fc-text-muted)]">
                当前轨迹无 WAL 事件记录。
              </div>
            ) : (
              <div className="max-h-[460px] space-y-1.5 overflow-y-auto pr-1">
                {visibleEvents.map((ev, idx) => {
                  const isCurrent = idx === safeCursor;
                  const isDeferred = ev.event_type === "scheduler.deferred";
                  const isGate = ev.event_type === "run.needs_human";
                  const isMerged = ev.event_type === "run.merged";

                  return (
                    <button
                      key={`ev-${ev.seq}`}
                      type="button"
                      data-testid={`wal-event-${ev.seq}`}
                      onClick={() => {
                        setIsPlaying(false);
                        onCursorChange(idx);
                      }}
                      className={`block w-full cursor-pointer rounded-md border px-3 py-2 text-left transition-colors ${
                        isCurrent
                          ? "border-[var(--fc-accent)] bg-[var(--fc-accent-bg)]/55"
                          : "border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] hover:bg-[var(--fc-surface)]"
                      }`}
                    >
                      <div className="flex flex-wrap items-center justify-between gap-1.5">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="fc-mono text-[10.5px] font-semibold text-[var(--fc-text-muted)]">
                            #{ev.seq}
                          </span>
                          <span
                            className={`fc-pill fc-mono text-[10px] ${
                              isGate
                                ? "fc-pill-rose"
                                : isDeferred
                                  ? "fc-pill-amber"
                                  : isMerged
                                    ? "fc-pill-emerald"
                                    : "fc-pill-blue"
                            }`}
                          >
                            {ev.event_type}
                          </span>
                          {ev.spec_id ? (
                            <span className="fc-pill fc-pill-neutral fc-mono text-[10px]">
                              {ev.spec_id}
                            </span>
                          ) : null}
                        </div>
                        <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                          +{ev.offset_ms}ms
                        </span>
                      </div>
                      <div className="mt-1 text-[11.5px] leading-snug text-[var(--fc-text-secondary)]">
                        {ev.message}
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </div>

          {/* Deep Links into Source Modules & Matching Tours */}
          <div className="fc-panel p-4" data-testid="trace-deep-links">
            <div className="mb-2.5 flex items-center gap-2">
              <Layers className="h-4 w-4 text-[var(--fc-accent)]" />
              <h2 className="m-0 text-[13px] font-semibold text-[var(--fc-text)]">
                直跳源码实现符号与关联导览
              </h2>
            </div>
            <div className="flex flex-wrap gap-2">
              {sourceAnchors.map((anchor) => (
                <button
                  key={`${anchor.modulePath}:${anchor.symbol ?? ""}`}
                  type="button"
                  data-testid={`trace-jump-module-${anchor.modulePath}`}
                  onClick={() =>
                    onJumpToModule(anchor.modulePath, anchor.symbol)
                  }
                  className="fc-btn px-2.5 py-1.5 text-[11.5px]"
                >
                  <span className="fc-mono text-[var(--fc-accent)]">
                    {anchor.label}
                  </span>
                  <ArrowRight className="h-3 w-3 text-[var(--fc-text-muted)]" />
                </button>
              ))}
              {relatedTours.map((tour) => (
                <button
                  key={`link-${tour.id}`}
                  type="button"
                  onClick={() => onJumpToTour(tour.id)}
                  className="fc-btn fc-btn-accent px-2.5 py-1.5 text-[11.5px]"
                >
                  <Route className="h-3.5 w-3.5" />
                  <span>{tour.title}</span>
                </button>
              ))}
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
