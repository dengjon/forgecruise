import {
  Check,
  CheckCircle2,
  Copy,
  GitMerge,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  XCircle,
} from "lucide-react";
import type { FourGateSimulationResult } from "../utils/policySimulators";

export interface GatePipelineDiagramProps {
  result: FourGateSimulationResult;
  targetBranch: string;
  copiedCli: string | null;
  onCopyCli: (cli: string) => void;
}

const SHORT_GATE_TITLES: Record<string, { badge: string; name: string }> = {
  spec_review_required: { badge: "Gate #1", name: "前置契约" },
  path_boundary_violation: { badge: "Gate #2", name: "路径守卫" },
  circuit_breaker_tripped: { badge: "Gate #3", name: "审查与熔断" },
  awaiting_pr_approval: { badge: "Gate #4", name: "主干审批" },
};

function PipelineConnector({ state }: { state: "passed" | "blocked" | "skipped" }) {
  const strokeColor =
    state === "passed"
      ? "var(--fc-emerald)"
      : state === "blocked"
        ? "var(--fc-rose)"
        : "var(--fc-border-strong)";

  return (
    <div
      aria-hidden="true"
      className="hidden shrink-0 items-center justify-center lg:flex"
    >
      <svg
        width="34"
        height="24"
        viewBox="0 0 34 24"
        fill="none"
        className="overflow-visible"
      >
        <line
          x1="0"
          y1="12"
          x2="25"
          y2="12"
          stroke={strokeColor}
          strokeWidth={state === "passed" ? 2.4 : 1.8}
          strokeDasharray={state === "skipped" ? "4 4" : undefined}
          className={state === "passed" ? "fc-flow-animated" : undefined}
        />
        {state === "blocked" ? (
          <g transform="translate(22, 12)">
            <circle r="5" fill="var(--fc-rose)" />
            <line
              x1="-2"
              y1="-2"
              x2="2"
              y2="2"
              stroke="#ffffff"
              strokeWidth="1.5"
            />
            <line
              x1="2"
              y1="-2"
              x2="-2"
              y2="2"
              stroke="#ffffff"
              strokeWidth="1.5"
            />
          </g>
        ) : (
          <polygon
            points="23,7 33,12 23,17"
            fill={strokeColor}
            opacity={state === "skipped" ? 0.5 : 1}
          />
        )}
      </svg>
    </div>
  );
}

export function GatePipelineDiagram({
  result,
  targetBranch,
  copiedCli,
  onCopyCli,
}: GatePipelineDiagramProps) {
  const mergeStatus: "passed" | "skipped" = result.passedAllGates
    ? "passed"
    : "skipped";

  const activeStage =
    result.stages.find((stage) => stage.status === "blocked") ?? null;

  return (
    <div
      className="fc-panel-recessed space-y-3.5 p-4"
      data-testid="gate-pipeline-diagram"
    >
      {/* Prominent Verdict Banner + Copyable Recovery CLI */}
      <div
        className={`flex flex-wrap items-center justify-between gap-2.5 rounded-lg border px-3.5 py-2.5 ${
          result.passedAllGates
            ? "border-[var(--fc-emerald-border)] bg-[var(--fc-emerald-bg)]/55"
            : "border-[var(--fc-rose-border)] bg-[var(--fc-rose-bg)]/55"
        }`}
      >
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <span
            data-testid="sim-gates-verdict"
            className={`fc-pill font-semibold ${
              result.passedAllGates ? "fc-pill-emerald" : "fc-pill-rose"
            }`}
          >
            {result.passedAllGates ? (
              <CheckCircle2 className="h-3.5 w-3.5" />
            ) : (
              <ShieldAlert className="h-3.5 w-3.5" />
            )}
            <span>{result.overallVerdictZh}</span>
          </span>
          <span className="fc-pill fc-pill-neutral fc-mono text-[10px]">
            target: {targetBranch}
            {result.targetBranchProtected ? " (protected)" : " (auto-merge)"}
          </span>
        </div>

        {result.suggestedCli ? (
          <button
            type="button"
            data-testid="sim-gates-cli"
            onClick={() => onCopyCli(result.suggestedCli!)}
            className="fc-btn fc-btn-accent fc-mono px-2.5 py-1 text-[11px]"
          >
            <Terminal className="h-3 w-3" />
            <span>{result.suggestedCli}</span>
            {copiedCli === result.suggestedCli ? (
              <Check className="h-3 w-3 text-[var(--fc-emerald)]" />
            ) : (
              <Copy className="h-3 w-3" />
            )}
          </button>
        ) : (
          <span className="fc-pill fc-pill-emerald fc-mono text-[10.5px]">
            0 人工介入 · 自动合入归档
          </span>
        )}
      </div>

      {/* Horizontal 5-Stage Animated Factory Pipeline */}
      <div
        className="flex flex-col gap-2 lg:flex-row lg:items-stretch"
        role="list"
        aria-label="四道门控与自动合入工厂流水线"
      >
        {result.stages.map((stage) => {
          const shortMeta = SHORT_GATE_TITLES[stage.gateId] ?? {
            badge: "Gate",
            name: stage.titleZh,
          };
          const isPassed = stage.status === "passed";
          const isBlocked = stage.status === "blocked";

          return (
            <div
              key={stage.gateId}
              className="flex min-w-0 flex-1 flex-col items-stretch lg:flex-row lg:items-center"
              role="listitem"
            >
              <div
                data-testid={`sim-gate-stage-${stage.gateId}`}
                data-status={stage.status}
                className={`relative flex min-w-0 flex-1 flex-col justify-between rounded-lg border p-2.5 transition-all ${
                  isPassed
                    ? "border-[var(--fc-emerald-border)] bg-[var(--fc-emerald-bg)]/40"
                    : isBlocked
                      ? "border-[var(--fc-rose)] bg-[var(--fc-rose-bg)]/60 ring-2 ring-[var(--fc-rose-border)]"
                      : "border-dashed border-[var(--fc-border)] bg-[var(--fc-surface)] opacity-55"
                }`}
              >
                <div>
                  <div className="flex items-center justify-between gap-1">
                    <span className="fc-mono text-[10px] font-semibold text-[var(--fc-text-muted)]">
                      {shortMeta.badge}
                    </span>
                    {isPassed ? (
                      <ShieldCheck className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
                    ) : isBlocked ? (
                      <XCircle className="h-3.5 w-3.5 text-[var(--fc-rose)]" />
                    ) : (
                      <span className="fc-mono text-[9.5px] text-[var(--fc-text-muted)]">
                        SKIP
                      </span>
                    )}
                  </div>
                  <div className="mt-1 text-[12px] font-semibold text-[var(--fc-text)]">
                    {shortMeta.name}
                  </div>
                  <div className="mt-1">
                    <span
                      className={`fc-pill fc-mono text-[9.5px] ${
                        isPassed
                          ? "fc-pill-emerald"
                          : isBlocked
                            ? "fc-pill-rose font-semibold"
                            : "fc-pill-neutral"
                      }`}
                    >
                      {isBlocked
                        ? "⛔ 门控拦截"
                        : isPassed
                          ? "✓ passed"
                          : "skipped"}
                    </span>
                  </div>
                </div>
                <p className="m-0 mt-2 text-[10.5px] leading-snug text-[var(--fc-text-secondary)]">
                  {stage.detailZh}
                </p>
              </div>

              <PipelineConnector
                state={isPassed ? "passed" : isBlocked ? "blocked" : "skipped"}
              />
            </div>
          );
        })}

        {/* Stage 5: Squash Merge & Archive Terminal */}
        <div
          className="flex min-w-0 flex-1 flex-col items-stretch lg:flex-row lg:items-center"
          role="listitem"
        >
          <div
            data-testid="sim-gate-stage-squash_merge"
            data-status={mergeStatus}
            className={`flex min-w-0 flex-1 flex-col justify-between rounded-lg border p-2.5 transition-all ${
              result.passedAllGates
                ? "border-[var(--fc-emerald)] bg-[var(--fc-emerald-bg)]/55 ring-2 ring-[var(--fc-emerald-border)]"
                : "border-dashed border-[var(--fc-border)] bg-[var(--fc-surface)] opacity-50"
            }`}
          >
            <div>
              <div className="flex items-center justify-between gap-1">
                <span className="fc-mono text-[10px] font-semibold text-[var(--fc-text-muted)]">
                  Stage #5
                </span>
                <GitMerge
                  className={`h-3.5 w-3.5 ${
                    result.passedAllGates
                      ? "text-[var(--fc-emerald)]"
                      : "text-[var(--fc-text-muted)]"
                  }`}
                />
              </div>
              <div className="mt-1 text-[12px] font-semibold text-[var(--fc-text)]">
                Squash Merge 归档
              </div>
              <div className="mt-1">
                <span
                  className={`fc-pill fc-mono text-[9.5px] ${
                    result.passedAllGates
                      ? "fc-pill-emerald font-semibold"
                      : "fc-pill-neutral"
                  }`}
                >
                  {result.passedAllGates ? "✓ 自动合入" : "等待上游放行"}
                </span>
              </div>
            </div>
            <p className="m-0 mt-2 text-[10.5px] leading-snug text-[var(--fc-text-secondary)]">
              {result.passedAllGates
                ? `经 Merge Queue 串行合入 ${targetBranch} 并归档 spec.md 至 archive/`
                : "上游门控触发 Needs You，合并队列与归档阶段保持挂起。"}
            </p>
          </div>
        </div>
      </div>

      {/* Focused Stopping Gate Diagnostic Callout */}
      {activeStage ? (
        <div
          className="rounded-lg border border-[var(--fc-amber-border)] bg-[var(--fc-amber-bg)]/35 px-3 py-2 text-[11.5px] text-[var(--fc-text-secondary)]"
          data-testid="gate-pipeline-blocker-callout"
        >
          <strong className="text-[var(--fc-text)]">
            当前拦停点 · {activeStage.titleZh}：
          </strong>
          {activeStage.detailZh}
        </div>
      ) : null}
    </div>
  );
}
