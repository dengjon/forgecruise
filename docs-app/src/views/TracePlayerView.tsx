import {
  Activity,
  AlertTriangle,
  ArrowRight,
  Bookmark,
  Check,
  CheckCircle2,
  Clock,
  Code2,
  Copy,
  Cpu,
  Database,
  Eye,
  FastForward,
  FlaskConical,
  GitMerge,
  GitPullRequest,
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
  Wrench,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import {
  ReviewFunnelDiagram,
  type FunnelStageItem,
} from "../components/ReviewFunnelDiagram";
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

interface StepKindMeta {
  label: string;
  shortLabel: string;
  colorVar: string;
  bgVar: string;
  pillClass: string;
  icon: typeof Code2;
}

const STEP_KIND_META: Record<string, StepKindMeta> = {
  coding: {
    label: "Coding",
    shortLabel: "Code",
    colorVar: "var(--fc-accent)",
    bgVar: "var(--fc-accent-bg)",
    pillClass: "fc-pill-accent",
    icon: Code2,
  },
  autofix: {
    label: "Auto-Fix",
    shortLabel: "Fix",
    colorVar: "var(--fc-violet)",
    bgVar: "var(--fc-violet-bg)",
    pillClass: "fc-pill-violet",
    icon: Wrench,
  },
  path_check: {
    label: "Path Guard",
    shortLabel: "Guard",
    colorVar: "var(--fc-amber)",
    bgVar: "var(--fc-amber-bg)",
    pillClass: "fc-pill-amber",
    icon: ShieldCheck,
  },
  review: {
    label: "Review",
    shortLabel: "Rev",
    colorVar: "var(--fc-blue)",
    bgVar: "var(--fc-blue-bg)",
    pillClass: "fc-pill-blue",
    icon: Eye,
  },
  verify: {
    label: "Verify",
    shortLabel: "Test",
    colorVar: "var(--fc-emerald)",
    bgVar: "var(--fc-emerald-bg)",
    pillClass: "fc-pill-emerald",
    icon: FlaskConical,
  },
  pr_sync: {
    label: "PR Sync",
    shortLabel: "PR",
    colorVar: "var(--fc-text-secondary)",
    bgVar: "var(--fc-surface-muted)",
    pillClass: "fc-pill-neutral",
    icon: GitPullRequest,
  },
  merge: {
    label: "Merge Queue",
    shortLabel: "Merge",
    colorVar: "var(--fc-emerald)",
    bgVar: "var(--fc-emerald-bg)",
    pillClass: "fc-pill-emerald",
    icon: GitMerge,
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

interface TraceBookmark {
  id: string;
  label: string;
  eventIndex: number;
  tone: "amber" | "blue" | "violet" | "rose" | "emerald" | "accent";
}

interface HudSlotState {
  slotIndex: number;
  specId: string | null;
  stepLabel: string | null;
  status: "active" | "idle";
}

interface HudLockBadge {
  id: string;
  label: string;
  tone: "amber" | "blue" | "rose" | "emerald" | "violet" | "neutral";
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

function extractBlockingSpecFromDeferMessage(message: string): string | null {
  const match = message.match(/active Spec\s+([A-Z]+-\d+)/i);
  return match ? match[1] : null;
}

function computeTurningPointBookmarks(trace: GoldenTrace): TraceBookmark[] {
  const events = trace.events;
  if (events.length === 0) return [];

  const bookmarks: TraceBookmark[] = [];
  const usedIndices = new Set<number>();

  const pushUnique = (bm: TraceBookmark) => {
    if (
      bm.eventIndex < 0 ||
      bm.eventIndex >= events.length ||
      usedIndices.has(bm.eventIndex)
    ) {
      return;
    }
    usedIndices.add(bm.eventIndex);
    bookmarks.push(bm);
  };

  // 1. Path overlap deferral
  const deferIdx = events.findIndex(
    (e) => e.event_type === "scheduler.deferred",
  );
  if (deferIdx >= 0) {
    pushUnique({
      id: "bm-defer",
      label: "⚡ 触发路径重叠避让",
      eventIndex: deferIdx,
      tone: "amber",
    });
  }

  // 2. Skeptic Verifier refutation
  const skepticIdx = events.findIndex(
    (e) => e.event_type === "review.skeptic_verified",
  );
  if (skepticIdx >= 0) {
    pushUnique({
      id: "bm-skeptic",
      label: "🔍 Skeptic 反驳误报",
      eventIndex: skepticIdx,
      tone: "blue",
    });
  }

  // 3. PoC red-light confirmation
  const pocIdx = events.findIndex(
    (e) => e.event_type === "review.poc_verified",
  );
  if (pocIdx >= 0) {
    pushUnique({
      id: "bm-poc",
      label: "🧪 PoC 红灯实锤",
      eventIndex: pocIdx,
      tone: "amber",
    });
  }

  // 4. Round 1 Auto-Fix convergence
  const autofixIdx = events.findIndex(
    (e) =>
      e.event_type === "run.phase_changed" &&
      e.message.toLowerCase().includes("auto-fix"),
  );
  if (autofixIdx >= 0 && trace.id === "trace-review-convergence-poc") {
    pushUnique({
      id: "bm-autofix",
      label: "🔁 Round 1 Auto-Fix 收敛",
      eventIndex: autofixIdx,
      tone: "violet",
    });
  }

  // 5. Needs You human gates
  const gateEvents = events
    .map((ev, idx) => ({ ev, idx }))
    .filter(({ ev }) => ev.event_type === "run.needs_human");
  for (const { ev, idx } of gateEvents) {
    const specGate = trace.spec_gates.find((g) => g.spec_id === ev.spec_id);
    const gateName = specGate?.active_gate ?? "needs_human";
    const shortTag =
      gateName === "path_boundary_violation"
        ? "🚦 触发 path_boundary_violation"
        : gateName === "circuit_breaker_tripped"
          ? "🔥 触发 circuit_breaker_tripped"
          : gateName === "awaiting_pr_approval"
            ? "🛡️ 触发 awaiting_pr_approval"
            : `🚦 触发 ${gateName}`;
    pushUnique({
      id: `bm-gate-${gateName}-${idx}`,
      label: shortTag,
      eventIndex: idx,
      tone: "rose",
    });
  }

  // 6. Trial-merge freshness re-verification
  const reverifyIdx = events.findIndex(
    (e) => e.event_type === "run.merge_reverified",
  );
  if (reverifyIdx >= 0) {
    pushUnique({
      id: "bm-reverify",
      label: "🔄 Trial-Merge 试合并复验",
      eventIndex: reverifyIdx,
      tone: "blue",
    });
  }

  // 7. Isolated zero-lesson review (for clean zero-touch trace)
  if (bookmarks.length === 0) {
    const inReviewIdx = events.findIndex(
      (e) =>
        e.event_type === "run.phase_changed" &&
        e.message.includes("in_review"),
    );
    if (inReviewIdx >= 0) {
      pushUnique({
        id: "bm-review-iso",
        label: "🔒 独立审查 (0 经验隔离)",
        eventIndex: inReviewIdx,
        tone: "blue",
      });
    }
  }

  // 8. Deferred spec backfill start (if concurrent trace)
  if (deferIdx >= 0) {
    const deferredSpecId = events[deferIdx]?.spec_id;
    if (deferredSpecId) {
      const backfillIdx = events.findIndex(
        (e) => e.spec_id === deferredSpecId && e.event_type === "run.started",
      );
      if (backfillIdx >= 0) {
        pushUnique({
          id: "bm-backfill",
          label: `🚀 ${deferredSpecId} 解除避让补位`,
          eventIndex: backfillIdx,
          tone: "accent",
        });
      }
    }
  }

  // 9. Serialized Merge Queue
  const mergeQueueIdx = events.findIndex(
    (e) => e.event_type === "run.merge_queued",
  );
  if (mergeQueueIdx >= 0 && bookmarks.length < 4) {
    pushUnique({
      id: "bm-merge-queue",
      label: "✅ Merge Queue 串行合入",
      eventIndex: mergeQueueIdx,
      tone: "emerald",
    });
  }

  // 10. Final merge completion (if room for <= 4 milestones)
  const lastMergedIdx = (() => {
    for (let i = events.length - 1; i >= 0; i -= 1) {
      if (events[i].event_type === "run.merged") return i;
    }
    return -1;
  })();
  if (lastMergedIdx >= 0 && bookmarks.length < 4) {
    pushUnique({
      id: "bm-merged",
      label: "📦 验证通过并自动归档",
      eventIndex: lastMergedIdx,
      tone: "emerald",
    });
  }

  bookmarks.sort((a, b) => a.eventIndex - b.eventIndex);
  return bookmarks.slice(0, 4);
}

function getTonePillClass(tone: TraceBookmark["tone"] | HudLockBadge["tone"]): string {
  switch (tone) {
    case "amber":
      return "fc-pill-amber";
    case "blue":
      return "fc-pill-blue";
    case "violet":
      return "fc-pill-violet";
    case "rose":
      return "fc-pill-rose";
    case "emerald":
      return "fc-pill-emerald";
    case "accent":
      return "fc-pill-accent";
    default:
      return "fc-pill-neutral";
  }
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
  const [hoveredStepId, setHoveredStepId] = useState<string>("");
  const [copiedCli, setCopiedCli] = useState<string | null>(null);
  const [expandedPocId, setExpandedPocId] = useState<string>("");
  const [highlightedFindingId, setHighlightedFindingId] = useState<string>("");
  const [selectedFunnelStageId, setSelectedFunnelStageId] =
    useState<string>("");

  const activeTrace = useMemo(() => {
    if (traces.length === 0) return null;
    return traces.find((t) => t.id === selectedTraceId) ?? traces[0];
  }, [traces, selectedTraceId]);

  const events = activeTrace?.events ?? [];
  const maxCursor = Math.max(0, events.length - 1);

  const bookmarks = useMemo(
    () => (activeTrace ? computeTurningPointBookmarks(activeTrace) : []),
    [activeTrace],
  );

  // Smart default cursor: start on the first high-signal turning point rather than the idle final frame
  const defaultCursor = useMemo(() => {
    if (events.length === 0) return 0;
    if (bookmarks.length > 0 && bookmarks[0].eventIndex < maxCursor) {
      return bookmarks[0].eventIndex;
    }
    return Math.min(1, maxCursor);
  }, [events.length, bookmarks, maxCursor]);

  const safeCursor =
    events.length === 0
      ? 0
      : cursor === null
        ? defaultCursor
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

  // Reset transient selection state when switching trace
  useEffect(() => {
    setIsPlaying(false);
    setSelectedStepId("");
    setHoveredStepId("");
    setExpandedPocId("");
    setHighlightedFindingId("");
    setSelectedFunnelStageId("");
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

  // Live Frame HUD computation: active concurrency slots & held locks/guards at playheadMs
  const liveHud = useMemo(() => {
    if (!activeTrace) {
      return {
        capacity: 1,
        occupiedCount: 0,
        slots: [] as HudSlotState[],
        locks: [] as HudLockBadge[],
      };
    }

    const isConcurrentTrace =
      activeTrace.id === "trace-concurrent-merge-queue" ||
      activeTrace.events.some((e) => e.event_type === "scheduler.deferred");
    const capacity = isConcurrentTrace ? 2 : 1;

    const findStepLabelForSpec = (specId: string): string => {
      const specSteps = activeTrace.timeline_steps.filter(
        (s) => s.spec_id === specId,
      );
      const overlapping = specSteps.find(
        (s) => s.offset_ms <= playheadMs && playheadMs <= s.end_offset_ms,
      );
      if (overlapping) {
        return STEP_KIND_META[overlapping.kind]?.label ?? overlapping.kind;
      }
      const latestStarted = [...specSteps]
        .reverse()
        .find((s) => s.offset_ms <= playheadMs);
      if (latestStarted) {
        return STEP_KIND_META[latestStarted.kind]?.label ?? latestStarted.kind;
      }
      if (currentEvent?.spec_id === specId) {
        if (currentEvent.event_type === "run.needs_human") return "Needs You";
        if (currentEvent.event_type === "run.merged") return "Merged";
        if (currentEvent.event_type === "run.merge_queued") return "Merge Queue";
        if (currentEvent.event_type === "review.poc_verified") return "PoC Sandbox";
        if (currentEvent.event_type === "review.skeptic_verified") return "Skeptic";
      }
      return specSteps[0]
        ? (STEP_KIND_META[specSteps[0].kind]?.label ?? specSteps[0].kind)
        : "Coding";
    };

    const activeSpecIds: string[] = [];

    // 1. Overlapping runs at playheadMs
    for (const run of activeTrace.runs) {
      if (run.offset_ms <= playheadMs && playheadMs <= run.end_offset_ms) {
        if (!activeSpecIds.includes(run.spec_id)) {
          activeSpecIds.push(run.spec_id);
        }
      }
    }

    // 2. When scrubbed onto a `scheduler.deferred` event, both the blocking Spec and the parallel disjoint Spec occupy the 2 slots
    if (currentEvent?.event_type === "scheduler.deferred") {
      const blockingSpec = extractBlockingSpecFromDeferMessage(
        currentEvent.message,
      );
      if (blockingSpec && !activeSpecIds.includes(blockingSpec)) {
        activeSpecIds.unshift(blockingSpec);
      }
      for (const run of activeTrace.runs) {
        if (
          run.spec_id !== currentEvent.spec_id &&
          !activeSpecIds.includes(run.spec_id) &&
          activeSpecIds.length < capacity
        ) {
          activeSpecIds.push(run.spec_id);
        }
      }
    } else if (
      activeSpecIds.length === 0 &&
      currentEvent?.spec_id &&
      currentEvent.event_type !== "run.merged" &&
      currentEvent.event_type !== "run.needs_human"
    ) {
      activeSpecIds.push(currentEvent.spec_id);
    }

    const boundedActive = activeSpecIds.slice(0, capacity);
    const slots: HudSlotState[] = Array.from({ length: capacity }, (_, idx) => {
      const specId = boundedActive[idx] ?? null;
      return {
        slotIndex: idx + 1,
        specId,
        stepLabel: specId ? findStepLabelForSpec(specId) : null,
        status: specId ? "active" : "idle",
      };
    });

    // Live lock / exclusivity / guard badges
    const locks: HudLockBadge[] = [];

    // Check active defer wait windows
    for (const lane of swimlanes) {
      if (!lane.deferredEvent) continue;
      const deferStart = lane.deferredEvent.offset_ms;
      const runStart = lane.run?.offset_ms ?? activeTrace.total_duration_ms;
      if (
        currentEvent?.event_type === "scheduler.deferred" ||
        (playheadMs >= deferStart && playheadMs < runStart)
      ) {
        const blocker = extractBlockingSpecFromDeferMessage(
          lane.deferredEvent.message,
        );
        locks.push({
          id: `lock-defer-${lane.specId}`,
          label: blocker
            ? `path_overlap_policy: defer (${lane.specId} 避让 ${blocker})`
            : `path_overlap_policy: defer (${lane.specId} 排队避让)`,
          tone: "amber",
        });
      }
    }

    const evType = currentEvent?.event_type ?? "";
    const evMsg = (currentEvent?.message ?? "").toLowerCase();

    if (
      evType === "run.merge_queued" ||
      evType === "run.merge_reverified" ||
      evType === "run.merged" ||
      evMsg.includes("merging")
    ) {
      locks.push({
        id: "lock-merge-queue",
        label: "GitRepoLocks.merge_branch 串行合入",
        tone: "emerald",
      });
    }
    if (evType === "run.merge_reverified") {
      locks.push({
        id: "lock-trial-merge",
        label: "merge_freshness: trial_merge_verify",
        tone: "blue",
      });
    }
    if (evType === "review.poc_verified") {
      locks.push({
        id: "lock-poc-sandbox",
        label: "Ephemeral PoC Sandbox · 隔离复现验证",
        tone: "amber",
      });
    }
    if (evType === "review.skeptic_verified" || evMsg.includes("in_review")) {
      locks.push({
        id: "lock-epistemic-wall",
        label: "Epistemic Firewall · 独立审查 0 经验注入",
        tone: "blue",
      });
    }
    if (evType === "run.needs_human") {
      const gateInfo = activeTrace.spec_gates.find(
        (g) => g.spec_id === currentEvent?.spec_id,
      );
      locks.push({
        id: "lock-needs-human",
        label: gateInfo?.active_gate
          ? `Needs You 门控拦截 · ${gateInfo.active_gate}`
          : "Needs You 门控拦截",
        tone: "rose",
      });
    }
    if (evMsg.includes("auto-fix")) {
      locks.push({
        id: "lock-autofix",
        label: "Bounded Auto-Fix · 有界修复注入证据",
        tone: "violet",
      });
    }

    if (locks.length === 0) {
      locks.push({
        id: "lock-worktree-sandbox",
        label: "GitWorktreeSandbox 隔离工作树 (Hooks 已禁用)",
        tone: "neutral",
      });
    }

    return {
      capacity,
      occupiedCount: boundedActive.length,
      slots,
      locks,
    };
  }, [activeTrace, playheadMs, currentEvent, swimlanes]);

  const inspectedStep = useMemo(() => {
    if (!activeTrace || activeTrace.timeline_steps.length === 0) return null;
    if (selectedStepId) {
      const exact = activeTrace.timeline_steps.find(
        (s) => s.id === selectedStepId,
      );
      if (exact) return exact;
    }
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

  const timeTicks = useMemo(() => {
    const dur = activeTrace?.total_duration_ms ?? 0;
    return [
      { pct: 0, label: "0ms" },
      { pct: 25, label: `${Math.round(dur * 0.25)}ms` },
      { pct: 50, label: `${Math.round(dur * 0.5)}ms` },
      { pct: 75, label: `${Math.round(dur * 0.75)}ms` },
      { pct: 100, label: `${dur}ms` },
    ];
  }, [activeTrace?.total_duration_ms]);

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

  const handleFunnelStageSelect = (stage: FunnelStageItem) => {
    setIsPlaying(false);
    setSelectedFunnelStageId(stage.id);
    if (stage.eventIndex !== null) {
      onCursorChange(stage.eventIndex);
    }
    if (stage.stepId) {
      setSelectedStepId(stage.stepId);
    }
    if (stage.findingId) {
      setHighlightedFindingId(stage.findingId);
      if (stage.expandPoc) {
        setExpandedPocId(stage.findingId);
      }
    } else {
      setHighlightedFindingId("");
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
              实时执行轨迹调试器（Live Execution Trace Debugger）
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

      {/* Live Frame HUD Strip (Synchronized with Playback Cursor) */}
      <section
        className="fc-panel space-y-3 border-[var(--fc-accent-border)] p-4"
        data-testid="trace-live-hud"
        aria-label="实时帧状态监控 HUD"
      >
        <div className="grid grid-cols-1 gap-3 lg:grid-cols-12">
          {/* Active Concurrency Slots */}
          <div
            className="fc-panel-recessed p-3 lg:col-span-5"
            data-testid="hud-concurrency-slots"
          >
            <div className="mb-2 flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-[11.5px] font-semibold text-[var(--fc-text)]">
                <Cpu className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
                <span>活跃并发槽位（Concurrency Slots）</span>
              </span>
              <span
                data-testid="hud-slot-occupancy"
                className={`fc-pill fc-mono text-[10px] font-semibold ${
                  liveHud.occupiedCount >= liveHud.capacity
                    ? "fc-pill-amber"
                    : liveHud.occupiedCount > 0
                      ? "fc-pill-emerald"
                      : "fc-pill-neutral"
                }`}
              >
                {liveHud.occupiedCount} / {liveHud.capacity}{" "}
                {liveHud.occupiedCount >= liveHud.capacity
                  ? "占满"
                  : liveHud.occupiedCount > 0
                    ? "活跃"
                    : "空闲"}
              </span>
            </div>
            <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
              {liveHud.slots.map((slot) => (
                <div
                  key={`slot-${slot.slotIndex}`}
                  data-testid={`hud-slot-${slot.slotIndex}`}
                  className={`flex items-center justify-between gap-2 rounded-md border px-2.5 py-1.5 text-[11px] ${
                    slot.status === "active"
                      ? "border-[var(--fc-accent-border)] bg-[var(--fc-accent-bg)]/50 text-[var(--fc-text)]"
                      : "border-dashed border-[var(--fc-border)] bg-[var(--fc-surface)] text-[var(--fc-text-muted)]"
                  }`}
                >
                  <span className="fc-mono font-semibold">
                    Slot {slot.slotIndex}:{" "}
                    {slot.specId ? `${slot.specId} · ${slot.stepLabel}` : "空闲"}
                  </span>
                  <span
                    className={`h-2 w-2 shrink-0 rounded-full ${
                      slot.status === "active"
                        ? "bg-[var(--fc-emerald)]"
                        : "bg-[var(--fc-border-strong)]"
                    }`}
                  />
                </div>
              ))}
            </div>
          </div>

          {/* Lock & Exclusivity Guards */}
          <div
            className="fc-panel-recessed p-3 lg:col-span-7"
            data-testid="hud-lock-indicators"
          >
            <div className="mb-2 flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-[11.5px] font-semibold text-[var(--fc-text)]">
                <Lock className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
                <span>实时锁状态与互斥守卫（Active Guards & Locks）</span>
              </span>
              <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                @{playheadMs}ms
              </span>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {liveHud.locks.map((lock) => (
                <span
                  key={lock.id}
                  data-testid={`hud-lock-${lock.id}`}
                  className={`fc-pill fc-mono text-[10.5px] ${getTonePillClass(lock.tone)}`}
                >
                  {lock.label}
                </span>
              ))}
            </div>
          </div>
        </div>

        {/* Current Focused Event Single-Row Banner */}
        {currentEvent ? (
          <div
            className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-muted)] px-3 py-2"
            data-testid="hud-focused-event"
          >
            <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
              <span className="fc-pill fc-pill-accent fc-mono text-[10.5px] font-semibold">
                #{currentEvent.seq} · {currentEvent.event_type}
              </span>
              {currentEvent.spec_id ? (
                <span className="fc-pill fc-pill-neutral fc-mono text-[10.5px]">
                  {currentEvent.spec_id}
                </span>
              ) : null}
              <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                +{currentEvent.offset_ms}ms
              </span>
              <span className="min-w-0 truncate text-[12px] text-[var(--fc-text)]">
                {currentEvent.message}
              </span>
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              {sourceAnchors[0] ? (
                <button
                  type="button"
                  data-testid="hud-jump-primary-module"
                  onClick={() =>
                    onJumpToModule(
                      sourceAnchors[0].modulePath,
                      sourceAnchors[0].symbol,
                    )
                  }
                  className="fc-btn px-2 py-0.5 text-[11px]"
                >
                  <Code2 className="h-3 w-3 text-[var(--fc-accent)]" />
                  <span className="fc-mono">{sourceAnchors[0].label}</span>
                </button>
              ) : null}
              {relatedTours[0] ? (
                <button
                  type="button"
                  data-testid="hud-jump-primary-tour"
                  onClick={() => onJumpToTour(relatedTours[0].id)}
                  className="fc-btn fc-btn-accent px-2 py-0.5 text-[11px]"
                >
                  <Route className="h-3 w-3" />
                  <span>打开导览</span>
                </button>
              ) : null}
            </div>
          </div>
        ) : null}
      </section>

      {/* Time-Travel Transport Controls + Turning-Point Bookmarks */}
      <section
        className="fc-panel space-y-3 p-4"
        data-testid="trace-controls"
      >
        <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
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
        </div>

        {/* Key Turning-Point Bookmarks */}
        {bookmarks.length > 0 ? (
          <div
            className="flex flex-wrap items-center gap-1.5 border-t border-[var(--fc-border)] pt-2.5"
            data-testid="trace-bookmarks"
            role="group"
            aria-label="关键转折点书签"
          >
            <span className="mr-1 inline-flex items-center gap-1 text-[11px] font-semibold text-[var(--fc-text-muted)]">
              <Bookmark className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
              <span>关键转折点：</span>
            </span>
            {bookmarks.map((bm) => {
              const isActive = safeCursor === bm.eventIndex;
              return (
                <button
                  key={bm.id}
                  type="button"
                  data-testid={`trace-bookmark-${bm.id}`}
                  aria-pressed={isActive}
                  onClick={() => {
                    setIsPlaying(false);
                    onCursorChange(bm.eventIndex);
                  }}
                  className={`fc-pill cursor-pointer text-[11px] transition-all ${
                    isActive
                      ? `${getTonePillClass(bm.tone)} font-semibold ring-1 ring-[var(--fc-accent)]`
                      : "fc-pill-neutral hover:border-[var(--fc-accent)]"
                  }`}
                >
                  <span>{bm.label}</span>
                  <span className="fc-mono text-[10px] opacity-75">
                    #{bm.eventIndex + 1}
                  </span>
                </button>
              );
            })}
          </div>
        ) : null}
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
            <span className="fc-pill fc-pill-accent">
              <Code2 className="h-3 w-3" />
              Coding
            </span>
            <span className="fc-pill fc-pill-amber">
              <ShieldCheck className="h-3 w-3" />
              Path Guard / Defer
            </span>
            <span className="fc-pill fc-pill-blue">
              <Eye className="h-3 w-3" />
              Review (0 Lessons)
            </span>
            <span className="fc-pill fc-pill-violet">
              <Wrench className="h-3 w-3" />
              Auto-Fix
            </span>
            <span className="fc-pill fc-pill-emerald">
              <GitMerge className="h-3 w-3" />
              Verify / Merge Queue
            </span>
            <span className="fc-pill fc-pill-rose">
              <ShieldAlert className="h-3 w-3" />
              Needs You
            </span>
          </div>
        </div>

        {/* Synchronized Horizontal Time-Axis Ruler + Playhead Marker */}
        <div
          className="relative mb-2.5 h-7 rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3"
          data-testid="trace-time-axis"
        >
          <div className="relative h-full w-full">
            {timeTicks.map((tick) => (
              <div
                key={tick.pct}
                style={{ left: `${tick.pct}%` }}
                className={`absolute top-0 flex h-full flex-col justify-between py-0.5 ${
                  tick.pct === 100
                    ? "-translate-x-full items-end"
                    : tick.pct === 0
                      ? "items-start"
                      : "-translate-x-1/2 items-center"
                }`}
              >
                <span className="fc-mono text-[10px] text-[var(--fc-text-muted)]">
                  {tick.label}
                </span>
                <span className="h-1.5 w-px bg-[var(--fc-border-strong)]" />
              </div>
            ))}
            {/* Moving Playhead Pill on Axis */}
            <div
              data-testid="trace-playhead-marker"
              style={{ left: `${playheadPct}%` }}
              className="pointer-events-none absolute top-0.5 z-20 -translate-x-1/2 rounded bg-[var(--fc-rose)] px-1.5 py-0.5 text-[9.5px] font-semibold text-white shadow-xs fc-mono"
            >
              +{playheadMs}ms
            </div>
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

                {/* Gantt Track Bar (overflow-visible for crisp hover/focus popover tooltips) */}
                <div className="relative h-10 w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)]">
                  {/* Subtle vertical grid lines matching ruler ticks */}
                  {[25, 50, 75].map((pct) => (
                    <div
                      key={pct}
                      aria-hidden="true"
                      style={{ left: `${pct}%` }}
                      className="pointer-events-none absolute bottom-0 top-0 w-px bg-[var(--fc-border)]/60"
                    />
                  ))}

                  {/* Vertical Playhead Scanline */}
                  <div
                    aria-hidden="true"
                    data-testid={`swimlane-playhead-${lane.specId}`}
                    className="pointer-events-none absolute bottom-0 top-0 z-20 w-0.5 bg-[var(--fc-rose)] shadow-[0_0_6px_var(--fc-rose)]"
                    style={{ left: `${playheadPct}%` }}
                  />

                  {/* Deferred Waiting Window */}
                  {hasDeferWindow &&
                  deferStartMs !== null &&
                  runStartMs !== null ? (
                    <div
                      data-testid={`swimlane-defer-bar-${lane.specId}`}
                      title={`path_overlap_policy=defer 等待窗口 (${deferStartMs}ms - ${runStartMs}ms)`}
                      style={{
                        left: `${(deferStartMs / totalDurationMs) * 100}%`,
                        width: `${Math.max(
                          4,
                          ((runStartMs - deferStartMs) / totalDurationMs) * 100,
                        )}%`,
                        backgroundImage:
                          "repeating-linear-gradient(45deg, var(--fc-amber-bg), var(--fc-amber-bg) 6px, transparent 6px, transparent 12px)",
                        borderColor: "var(--fc-amber-border)",
                      }}
                      className="absolute bottom-1 top-1 flex items-center justify-center overflow-hidden rounded border border-dashed px-1.5 text-[10px] font-medium text-[var(--fc-amber)]"
                    >
                      <span className="whitespace-nowrap">
                        defer 避让 ({runStartMs - deferStartMs}ms)
                      </span>
                    </div>
                  ) : null}

                  {/* Pre-run Spec Review Gate Banner (e.g. FEAT-001) */}
                  {lane.steps.length === 0 && activeGateName ? (
                    <div className="flex h-full items-center gap-2 px-3 text-[11px] text-[var(--fc-rose)]">
                      <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                      <span className="truncate font-medium">
                        {GATE_LABELS[activeGateName] ?? activeGateName}：
                        {lane.gate?.gate_reason ||
                          "尚未启动 Worktree，等待人工审批"}
                      </span>
                    </div>
                  ) : null}

                  {/* Timeline Step Segments: semantic icons + non-truncated labels + rich hover/focus tooltips */}
                  {lane.steps.map((step) => {
                    const meta = STEP_KIND_META[step.kind] ?? {
                      label: step.kind,
                      shortLabel: step.kind.slice(0, 4),
                      colorVar: "var(--fc-accent)",
                      bgVar: "var(--fc-surface-muted)",
                      pillClass: "fc-pill-neutral",
                      icon: Activity,
                    };
                    const StepIcon = meta.icon;
                    const leftPct = (step.offset_ms / totalDurationMs) * 100;
                    const rawWidthPct =
                      (Math.max(1, step.end_offset_ms - step.offset_ms) /
                        totalDurationMs) *
                      100;
                    const widthPct = Math.max(2.6, rawWidthPct);
                    const isFailed = step.status === "failed";
                    const isReached = step.offset_ms <= playheadMs;
                    const isInspected = inspectedStep?.id === step.id;
                    const isHovered = hoveredStepId === step.id;
                    const isWide = widthPct >= 14;
                    const isMedium = widthPct >= 7 && widthPct < 14;
                    const tooltipAlignRight = leftPct > 65;

                    return (
                      <div
                        key={step.id}
                        style={{
                          left: `${leftPct}%`,
                          width: `${widthPct}%`,
                        }}
                        className="absolute bottom-1 top-1 z-10"
                      >
                        <button
                          type="button"
                          data-testid={`swimlane-step-${step.id}`}
                          aria-label={`${lane.specId} ${meta.label} R${step.round_num} (${step.offset_ms}-${step.end_offset_ms}ms, ${step.status})`}
                          onClick={() => setSelectedStepId(step.id)}
                          onMouseEnter={() => setHoveredStepId(step.id)}
                          onMouseLeave={() =>
                            setHoveredStepId((prev) =>
                              prev === step.id ? "" : prev,
                            )
                          }
                          onFocus={() => setHoveredStepId(step.id)}
                          onBlur={() =>
                            setHoveredStepId((prev) =>
                              prev === step.id ? "" : prev,
                            )
                          }
                          title={`${lane.specId} · ${meta.label} (R${step.round_num}, ${step.offset_ms}-${step.end_offset_ms}ms): ${step.summary}`}
                          style={{
                            backgroundColor: isFailed
                              ? "var(--fc-rose-bg)"
                              : meta.bgVar,
                            borderColor: isInspected
                              ? "var(--fc-text)"
                              : isFailed
                                ? "var(--fc-rose)"
                                : meta.colorVar,
                            color: isFailed ? "var(--fc-rose)" : meta.colorVar,
                            opacity: isReached || isHovered ? 1 : 0.35,
                          }}
                          className="flex h-full w-full cursor-pointer items-center justify-center gap-1 overflow-hidden rounded border px-1 text-[10px] font-semibold transition-all hover:opacity-100"
                        >
                          <StepIcon className="h-3 w-3 shrink-0" />
                          {isWide ? (
                            <span className="whitespace-nowrap">
                              {meta.label}
                              {step.round_num > 0 ? ` R${step.round_num}` : ""}
                            </span>
                          ) : isMedium ? (
                            <span className="whitespace-nowrap">
                              {meta.shortLabel}
                            </span>
                          ) : null}
                        </button>

                        {/* Rich Accessible Popover Tooltip */}
                        {isHovered ? (
                          <div
                            role="tooltip"
                            data-testid={`step-tooltip-${step.id}`}
                            className={`pointer-events-none absolute bottom-full z-40 mb-2 w-72 rounded-lg border border-[var(--fc-border-strong)] bg-[var(--fc-surface)] p-2.5 text-left shadow-lg ${
                              tooltipAlignRight ? "right-0" : "left-0"
                            }`}
                          >
                            <div className="flex flex-wrap items-center justify-between gap-1">
                              <span className="inline-flex items-center gap-1 text-[11.5px] font-semibold text-[var(--fc-text)]">
                                <StepIcon className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
                                {lane.specId} · {meta.label} (R{step.round_num})
                              </span>
                              <span
                                className={`fc-pill fc-mono text-[9.5px] ${
                                  isFailed
                                    ? "fc-pill-rose"
                                    : "fc-pill-emerald"
                                }`}
                              >
                                {step.status}
                              </span>
                            </div>
                            <div className="fc-mono mt-1 text-[10px] text-[var(--fc-text-muted)]">
                              {step.offset_ms}ms – {step.end_offset_ms}ms (
                              {step.duration_ms}ms) · lessons_injected:{" "}
                              {step.lessons_injected.length > 0
                                ? `[${step.lessons_injected.join(", ")}]`
                                : "[]"}
                            </div>
                            <div className="mt-1 text-[11px] leading-snug text-[var(--fc-text-secondary)]">
                              {step.summary}
                            </div>
                          </div>
                        ) : null}
                      </div>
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

      {/* Prominent Visual Review Convergence Funnel (Above the fold for traces with review_findings) */}
      <ReviewFunnelDiagram
        trace={activeTrace}
        activeCursor={safeCursor}
        selectedStageId={selectedFunnelStageId}
        onSelectStage={handleFunnelStageSelect}
      />

      {/* Bottom 2-Column Precision Grid: Epistemic Proof & Review Evidence + WAL Event Ledger */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
        {/* Left: Epistemic Proof & Review Convergence Panel */}
        <section className="space-y-4 xl:col-span-6">
          {/* Epistemic Isolation Proof */}
          <div className="fc-panel p-4" data-testid="trace-epistemic-proof">
            <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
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
              <div className="rounded-lg border border-[var(--fc-accent-border)] bg-[var(--fc-accent-bg)]/35 p-3">
                <div className="flex items-center justify-between gap-1.5">
                  <span className="text-[11px] font-semibold text-[var(--fc-accent)]">
                    Coding / Auto-Fix（{epistemicSummary.codingSteps.length} 步）
                  </span>
                  <span className="fc-pill fc-pill-accent fc-mono text-[10px]">
                    {epistemicSummary.codingLessons.length > 0
                      ? `[${epistemicSummary.codingLessons.join(", ")}]`
                      : "[]"}
                  </span>
                </div>
                <div className="fc-mono mt-1.5 text-[12px] font-semibold text-[var(--fc-text)]">
                  lessons_injected:{" "}
                  {epistemicSummary.codingLessons.length > 0
                    ? `[${epistemicSummary.codingLessons.join(", ")}]`
                    : "[]"}
                </div>
                <p className="m-0 mt-1 text-[11px] text-[var(--fc-text-secondary)]">
                  仅对已激活（active）且路径作用域匹配的经验注入编码与 Auto-Fix 提示词。
                </p>
              </div>
              <div className="fc-boundary-wall bg-[var(--fc-emerald-bg)]/45 p-3">
                <div className="flex items-center justify-between gap-1.5">
                  <span className="text-[11px] font-semibold text-[var(--fc-emerald)]">
                    Independent Review（{epistemicSummary.reviewSteps.length} 步）
                  </span>
                  <span className="fc-pill fc-pill-emerald fc-mono text-[10px]">
                    <Lock className="h-2.5 w-2.5" />
                    物理隔离墙
                  </span>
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
          <div className="fc-panel p-4" data-testid="trace-review-convergence">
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
                  <span>
                    首轮独立审查零阻塞发现，直接进入确定性验证与合入队列。
                  </span>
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
                      const isHighlighted = highlightedFindingId === finding.id;

                      return (
                        <div
                          key={finding.id}
                          data-testid={`trace-finding-${finding.id}`}
                          data-highlighted={isHighlighted ? "true" : "false"}
                          className={`rounded-md border p-2.5 transition-all ${
                            isHighlighted
                              ? "border-[var(--fc-accent)] bg-[var(--fc-accent-bg)]/35 ring-2 ring-[var(--fc-accent-border)]"
                              : "border-[var(--fc-border)] bg-[var(--fc-surface)]"
                          }`}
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
