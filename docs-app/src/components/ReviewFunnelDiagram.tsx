import {
  ArrowRight,
  CheckCircle2,
  Eye,
  FlaskConical,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Wrench,
} from "lucide-react";
import { useMemo } from "react";
import type { GoldenTrace } from "../types/explorer";

export interface FunnelStageItem {
  id: string;
  order: number;
  titleZh: string;
  metricZh: string;
  detailZh: string;
  tone: "rose" | "blue" | "amber" | "violet" | "emerald";
  eventIndex: number | null;
  findingId: string | null;
  stepId: string | null;
  expandPoc?: boolean;
  icon: "eye" | "skeptic" | "poc" | "autofix" | "pass" | "breaker";
}

export interface ReviewFunnelDiagramProps {
  trace: GoldenTrace;
  activeCursor: number;
  selectedStageId: string;
  onSelectStage: (stage: FunnelStageItem) => void;
}

const TONE_STYLES: Record<
  FunnelStageItem["tone"],
  { border: string; bg: string; badge: string; iconColor: string }
> = {
  rose: {
    border: "border-[var(--fc-rose-border)]",
    bg: "bg-[var(--fc-rose-bg)]/45",
    badge: "fc-pill-rose",
    iconColor: "text-[var(--fc-rose)]",
  },
  blue: {
    border: "border-[var(--fc-blue-border)]",
    bg: "bg-[var(--fc-blue-bg)]/45",
    badge: "fc-pill-blue",
    iconColor: "text-[var(--fc-blue)]",
  },
  amber: {
    border: "border-[var(--fc-amber-border)]",
    bg: "bg-[var(--fc-amber-bg)]/45",
    badge: "fc-pill-amber",
    iconColor: "text-[var(--fc-amber)]",
  },
  violet: {
    border: "border-[var(--fc-violet-border)]",
    bg: "bg-[var(--fc-violet-bg)]/45",
    badge: "fc-pill-violet",
    iconColor: "text-[var(--fc-violet)]",
  },
  emerald: {
    border: "border-[var(--fc-emerald-border)]",
    bg: "bg-[var(--fc-emerald-bg)]/45",
    badge: "fc-pill-emerald",
    iconColor: "text-[var(--fc-emerald)]",
  },
};

function StageIcon({
  icon,
  className,
}: {
  icon: FunnelStageItem["icon"];
  className?: string;
}) {
  switch (icon) {
    case "eye":
      return <Eye className={className} />;
    case "skeptic":
      return <Sparkles className={className} />;
    case "poc":
      return <FlaskConical className={className} />;
    case "autofix":
      return <Wrench className={className} />;
    case "breaker":
      return <ShieldAlert className={className} />;
    default:
      return <CheckCircle2 className={className} />;
  }
}

export function buildReviewFunnelStages(trace: GoldenTrace): FunnelStageItem[] {
  if (trace.review_findings.length === 0) return [];

  const events = trace.events;
  const steps = trace.timeline_steps;
  const findings = trace.review_findings;

  const refutedFinding = findings.find(
    (f) => f.disposition === "refuted_by_verifier",
  );
  const pocConfirmedFinding = findings.find(
    (f) => f.disposition === "confirmed_by_poc" || f.poc_status === "confirmed",
  );

  // Full 5-stage Skeptic + PoC + Auto-Fix convergence funnel (trace-review-convergence-poc)
  if (refutedFinding || pocConfirmedFinding) {
    const round0Findings = findings.filter((f) => f.round_num === 0);
    const skepticEvIdx = events.findIndex(
      (e) => e.event_type === "review.skeptic_verified",
    );
    const pocEvIdx = events.findIndex(
      (e) => e.event_type === "review.poc_verified",
    );
    const autofixEvIdx = events.findIndex(
      (e) =>
        e.event_type === "run.phase_changed" &&
        e.message.toLowerCase().includes("auto-fix"),
    );
    const round0ReviewEvIdx = events.findIndex(
      (e) =>
        e.event_type === "run.phase_changed" &&
        e.message.includes("in_review"),
    );
    const round1ReviewEvIdx = events.findIndex(
      (e, idx) =>
        idx > Math.max(0, autofixEvIdx) &&
        e.event_type === "run.phase_changed" &&
        e.message.includes("in_review"),
    );
    const mergedEvIdx = events.findIndex((e) => e.event_type === "run.merged");

    const round0ReviewStep = steps.find(
      (s) => s.kind === "review" && s.round_num === 0,
    );
    const autofixStep = steps.find((s) => s.kind === "autofix");
    const round1ReviewStep = steps.find(
      (s) => s.kind === "review" && s.round_num >= 1,
    );
    const autofixLessons = autofixStep?.lessons_injected ?? [];
    const lessonsTag =
      autofixLessons.length > 0 ? `[${autofixLessons.join(", ")}]` : "[]";

    const refutedCount = findings.filter(
      (f) => f.disposition === "refuted_by_verifier",
    ).length;
    const confirmedCount = findings.filter(
      (f) => f.disposition === "confirmed_by_poc" || f.poc_status === "confirmed",
    ).length;

    return [
      {
        id: "funnel-r0-findings",
        order: 1,
        titleZh: "Round 0 发现",
        metricZh: `${round0Findings.length} 条阻塞候选`,
        detailZh: "独立审查（0 经验隔离）首次检出阻塞级问题",
        tone: "rose",
        eventIndex: round0ReviewEvIdx >= 0 ? round0ReviewEvIdx : 0,
        findingId: round0Findings[0]?.id ?? null,
        stepId: round0ReviewStep?.id ?? null,
        icon: "eye",
      },
      {
        id: "funnel-skeptic",
        order: 2,
        titleZh: "Skeptic Verifier",
        metricZh: `证伪 ${refutedCount} 条误报 → minor`,
        detailZh: "二审反驳不可达误报，仅放行真实疑点进沙箱",
        tone: "blue",
        eventIndex: skepticEvIdx >= 0 ? skepticEvIdx : null,
        findingId: refutedFinding?.id ?? null,
        stepId: round0ReviewStep?.id ?? null,
        icon: "skeptic",
      },
      {
        id: "funnel-poc-gate",
        order: 3,
        titleZh: "临时沙箱 PoC 门控",
        metricZh: `实锤 ${confirmedCount} 条红灯缺陷`,
        detailZh: "隔离 Worktree 执行 pytest exit=1 坐实缺陷并截取红灯证据",
        tone: "amber",
        eventIndex: pocEvIdx >= 0 ? pocEvIdx : null,
        findingId: pocConfirmedFinding?.id ?? null,
        stepId: round0ReviewStep?.id ?? null,
        expandPoc: true,
        icon: "poc",
      },
      {
        id: "funnel-autofix",
        order: 4,
        titleZh: "Round 1 Auto-Fix",
        metricZh: `注入红灯复现 + ${lessonsTag}`,
        detailZh: "携带 PoC 失败摘录与激活经验精准修复源码",
        tone: "violet",
        eventIndex: autofixEvIdx >= 0 ? autofixEvIdx : null,
        findingId: pocConfirmedFinding?.id ?? null,
        stepId: autofixStep?.id ?? null,
        icon: "autofix",
      },
      {
        id: "funnel-r1-pass",
        order: 5,
        titleZh: "Round 1 复审",
        metricZh: "0 Blocker · 放行合入",
        detailZh: "二轮独立审查零阻塞通过，验证并合入目标分支",
        tone: "emerald",
        eventIndex:
          mergedEvIdx >= 0
            ? mergedEvIdx
            : round1ReviewEvIdx >= 0
              ? round1ReviewEvIdx
              : events.length - 1,
        findingId: null,
        stepId: round1ReviewStep?.id ?? null,
        icon: "pass",
      },
    ];
  }

  // Multi-round convergence funnel (e.g. circuit breaker trace-human-gates)
  const rounds = Array.from(new Set(findings.map((f) => f.round_num))).sort(
    (a, b) => a - b,
  );
  const specId = findings[0].spec_id;
  const stages: FunnelStageItem[] = rounds.map((roundNum, idx) => {
    const roundFindings = findings.filter((f) => f.round_num === roundNum);
    const reviewStep = steps.find(
      (s) =>
        s.spec_id === specId && s.kind === "review" && s.round_num === roundNum,
    );
    const matchingEvents = events
      .map((ev, evIdx) => ({ ev, evIdx }))
      .filter(
        ({ ev }) =>
          ev.spec_id === specId &&
          ev.event_type === "run.phase_changed" &&
          ev.message.includes("in_review"),
      );
    const targetEvIdx = matchingEvents[idx]?.evIdx ?? null;

    return {
      id: `funnel-round-${roundNum}`,
      order: idx + 1,
      titleZh: `Round ${roundNum} 审查`,
      metricZh: `${roundFindings.length} 条未收敛 Major`,
      detailZh:
        roundNum === 0
          ? `${specId} 首轮独立审查检出 ${roundFindings.length} 条阻塞项`
          : `Auto-Fix 第 ${roundNum} 轮后仍余 ${roundFindings.length} 条复发项`,
      tone: roundNum === 0 ? "rose" : "amber",
      eventIndex: targetEvIdx,
      findingId: roundFindings[0]?.id ?? null,
      stepId: reviewStep?.id ?? null,
      icon: roundNum === 0 ? "eye" : "autofix",
    };
  });

  const breakerEvIdx = events.findIndex(
    (e) => e.spec_id === specId && e.event_type === "run.needs_human",
  );
  if (breakerEvIdx >= 0) {
    stages.push({
      id: "funnel-circuit-breaker",
      order: stages.length + 1,
      titleZh: "自动修复熔断",
      metricZh: "circuit_breaker_tripped",
      detailZh: "达到 max_autofix_rounds 上限，移交 Needs You 人工介入",
      tone: "rose",
      eventIndex: breakerEvIdx,
      findingId: findings[findings.length - 1]?.id ?? null,
      stepId: null,
      icon: "breaker",
    });
  }

  return stages;
}

export function ReviewFunnelDiagram({
  trace,
  activeCursor,
  selectedStageId,
  onSelectStage,
}: ReviewFunnelDiagramProps) {
  const stages = useMemo(() => buildReviewFunnelStages(trace), [trace]);

  if (stages.length === 0) {
    return null;
  }

  return (
    <section
      className="fc-panel p-4"
      data-testid="review-funnel-diagram"
      aria-label="审查收敛漏斗流程图"
    >
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <ShieldCheck className="h-4 w-4 text-[var(--fc-blue)]" />
          <h2 className="m-0 text-[13.5px] font-semibold text-[var(--fc-text)]">
            审查收敛漏斗图（Round 0 → Skeptic → PoC → Auto-Fix → 复审放行）
          </h2>
          <span className="fc-pill fc-pill-blue text-[10.5px]">
            点击任意阶段定位 WAL 事件与证据卡片
          </span>
        </div>
        <span className="fc-pill fc-pill-emerald fc-mono text-[10.5px]">
          {stages.length} 阶段收敛流水线
        </span>
      </div>

      {/* Horizontal Flow Pipeline */}
      <div className="flex flex-col gap-2 lg:flex-row lg:items-stretch">
        {stages.map((stage, idx) => {
          const style = TONE_STYLES[stage.tone];
          const isSelected = selectedStageId === stage.id;
          const isReached =
            stage.eventIndex === null || activeCursor >= stage.eventIndex;

          return (
            <div
              key={stage.id}
              className="flex min-w-0 flex-1 flex-col items-stretch lg:flex-row lg:items-center"
            >
              <button
                type="button"
                data-testid={`funnel-stage-${stage.id}`}
                aria-pressed={isSelected}
                onClick={() => onSelectStage(stage)}
                className={`group flex min-w-0 flex-1 cursor-pointer flex-col justify-between rounded-lg border p-3 text-left transition-all ${style.border} ${style.bg} ${
                  isSelected
                    ? "ring-2 ring-[var(--fc-accent)] shadow-sm"
                    : "hover:border-[var(--fc-accent)]"
                } ${isReached ? "opacity-100" : "opacity-55 hover:opacity-90"}`}
              >
                <div>
                  <div className="flex items-center justify-between gap-1.5">
                    <span className="inline-flex items-center gap-1.5 text-[11.5px] font-semibold text-[var(--fc-text)]">
                      <StageIcon
                        icon={stage.icon}
                        className={`h-3.5 w-3.5 shrink-0 ${style.iconColor}`}
                      />
                      <span className="truncate">{stage.titleZh}</span>
                    </span>
                    <span className="fc-mono text-[10px] text-[var(--fc-text-muted)]">
                      #{stage.order}
                    </span>
                  </div>
                  <div className="mt-1.5">
                    <span
                      className={`fc-pill fc-mono text-[10.5px] font-semibold ${style.badge}`}
                    >
                      {stage.metricZh}
                    </span>
                  </div>
                </div>
                <p className="m-0 mt-2 text-[11px] leading-snug text-[var(--fc-text-secondary)]">
                  {stage.detailZh}
                </p>
              </button>

              {idx < stages.length - 1 ? (
                <div
                  aria-hidden="true"
                  className="hidden shrink-0 items-center justify-center px-1 text-[var(--fc-text-muted)] lg:flex"
                >
                  <ArrowRight className="h-4 w-4" />
                </div>
              ) : null}
            </div>
          );
        })}
      </div>
    </section>
  );
}
