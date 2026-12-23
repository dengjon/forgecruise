import {
  BookOpen,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  ShieldOff,
  XCircle,
} from "lucide-react";
import {
  effectiveStepDurationMs,
  isUnresolvedOrRecurred,
  type AnnotatedFinding,
  type RoundGroup,
} from "../utils/convergence";
import { formatDurationMs } from "../utils/format";
import { FindingRow } from "./FindingRow";
import { StatusBadge } from "./StatusBadge";

function renderHighlightedDiff(diffText: string) {
  return diffText.split("\n").map((line, index) => {
    if (line.startsWith("+") && !line.startsWith("+++")) {
      return (
        <span key={index} className="fc-diff-add">
          {line}
        </span>
      );
    }
    if (line.startsWith("-") && !line.startsWith("---")) {
      return (
        <span key={index} className="fc-diff-del">
          {line}
        </span>
      );
    }
    if (line.startsWith("@@")) {
      return (
        <span key={index} className="fc-diff-hunk">
          {line}
        </span>
      );
    }
    return (
      <span key={index} className="block px-1">
        {line || " "}
      </span>
    );
  });
}

interface RunRoundCardProps {
  round: RoundGroup;
  open: boolean;
  unresolvedOnly: boolean;
  nowMs: number;
  expandedSteps: Record<string, boolean>;
  expandedFindings: Record<string, boolean>;
  onToggleRound: () => void;
  onToggleStep: (stepId: string) => void;
  onToggleFinding: (findingId: string) => void;
}

export function RunRoundCard({
  round,
  open,
  unresolvedOnly,
  nowMs,
  expandedSteps,
  expandedFindings,
  onToggleRound,
  onToggleStep,
  onToggleFinding,
}: RunRoundCardProps) {
  const lastReviewIdx = round.primarySteps.reduce(
    (acc, step, idx) => (step.kind === "review" ? idx : acc),
    -1,
  );

  const renderInlineFindings = (
    roundFindings: AnnotatedFinding[],
    roundNum: number,
  ) => {
    const visible = unresolvedOnly
      ? roundFindings.filter(isUnresolvedOrRecurred)
      : roundFindings;

    if (roundFindings.length === 0) return null;

    return (
      <div
        className="mt-2.5 space-y-1.5 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-2.5"
        aria-label={`Round ${roundNum} review findings`}
      >
        <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[var(--fc-text-muted)]">
          <span className="font-semibold text-[var(--fc-text-secondary)]">
            Review Findings ({visible.length}
            {unresolvedOnly ? ` / ${roundFindings.length}` : ""})
          </span>
          {unresolvedOnly && visible.length === 0 ? (
            <span>All findings in Round {roundNum} resolved or filtered.</span>
          ) : null}
        </div>
        {visible.length > 0 && (
          <div className="space-y-1.5">
            {visible.map((item) => (
              <FindingRow
                key={item.finding.id}
                item={item}
                isExpanded={Boolean(expandedFindings[item.finding.id])}
                onToggle={() => onToggleFinding(item.finding.id)}
              />
            ))}
          </div>
        )}
      </div>
    );
  };

  return (
    <section
      data-round-card={round.roundNum}
      className="overflow-hidden rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)]"
    >
      <button
        type="button"
        onClick={onToggleRound}
        aria-expanded={open}
        className="flex w-full cursor-pointer flex-wrap items-center justify-between gap-2 border-0 bg-[var(--fc-surface)] px-3.5 py-2.5 text-left hover:bg-[var(--fc-surface-muted)]"
      >
        <div className="flex flex-wrap items-center gap-2">
          {open ? (
            <ChevronDown className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
          )}
          <span className="fc-mono text-xs font-semibold">
            Round {round.roundNum}
          </span>
          <StatusBadge value={round.status} />

          {round.severityCounts.blocker > 0 && (
            <span className="fc-pill fc-pill-rose fc-mono !text-[10.5px]">
              {round.severityCounts.blocker} BLOCKER
            </span>
          )}
          {round.severityCounts.major > 0 && (
            <span className="fc-pill fc-pill-amber fc-mono !text-[10.5px]">
              {round.severityCounts.major} MAJOR
            </span>
          )}
          {round.severityCounts.minor > 0 && (
            <span className="fc-pill fc-pill-neutral fc-mono !text-[10.5px]">
              {round.severityCounts.minor} MINOR
            </span>
          )}
          {round.severityCounts.nit > 0 && (
            <span className="fc-pill fc-pill-neutral fc-mono !text-[10.5px]">
              {round.severityCounts.nit} NIT
            </span>
          )}
          {round.severityCounts.filtered > 0 && (
            <span className="fc-pill fc-pill-neutral fc-mono !text-[10.5px]">
              {round.severityCounts.filtered} FILTERED
            </span>
          )}
        </div>

        <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
          {formatDurationMs(round.durationMs)}
        </span>
      </button>

      {open && (
        <div className="fc-hairline-t space-y-2.5 p-3">
          {round.microSteps.length > 0 && (
            <div
              data-testid={`round-${round.roundNum}-micro-strip`}
              className="space-y-1.5 rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-3 py-1.5"
            >
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px]">
                {round.microSteps.map((micro) => {
                  const microHasDetails = Boolean(
                    micro.output_excerpt || micro.diff_excerpt,
                  );
                  const microOpen = Boolean(expandedSteps[micro.id]);
                  return (
                    <span
                      key={micro.id}
                      className="inline-flex items-center gap-1.5 text-[var(--fc-text-secondary)]"
                    >
                      {micro.status === "passed" ? (
                        <CheckCircle2 className="h-3 w-3 text-[var(--fc-emerald)]" />
                      ) : micro.status === "failed" ? (
                        <XCircle className="h-3 w-3 text-[var(--fc-rose)]" />
                      ) : (
                        <Clock className="h-3 w-3 text-[var(--fc-blue)]" />
                      )}
                      <span className="fc-mono font-medium text-[var(--fc-text)]">
                        {micro.kind}
                      </span>
                      <span className="max-w-[260px] truncate">
                        {micro.summary}
                      </span>
                      <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                        {formatDurationMs(
                          effectiveStepDurationMs(micro, nowMs),
                        )}
                      </span>
                      {microHasDetails && (
                        <button
                          type="button"
                          onClick={() => onToggleStep(micro.id)}
                          className="fc-btn !px-1.5 !py-0 !text-[10px]"
                        >
                          {microOpen ? "Hide" : "Details"}
                        </button>
                      )}
                    </span>
                  );
                })}
              </div>

              {round.microSteps.map((micro) => {
                if (!expandedSteps[micro.id]) return null;
                return (
                  <div
                    key={`${micro.id}-detail`}
                    className="space-y-1.5 pt-1"
                  >
                    {micro.output_excerpt ? (
                      <pre className="fc-panel-muted m-0 overflow-x-auto p-2 text-[11px] leading-relaxed">
                        {micro.output_excerpt}
                      </pre>
                    ) : null}
                    {micro.diff_excerpt ? (
                      <pre className="fc-panel-muted m-0 overflow-x-auto p-2 text-[11px] leading-relaxed">
                        {renderHighlightedDiff(micro.diff_excerpt)}
                      </pre>
                    ) : null}
                  </div>
                );
              })}
            </div>
          )}

          <div className="space-y-2">
            {round.primarySteps.map((step, idx) => {
              const hasDetails = Boolean(
                step.output_excerpt || step.diff_excerpt,
              );
              const isExpanded = Boolean(expandedSteps[step.id]);
              const isReview = step.kind === "review";
              const isCodingOrFix =
                step.kind === "coding" || step.kind === "autofix";
              const injected = step.lessons_injected ?? [];
              const stepDurationMs = effectiveStepDurationMs(step, nowMs);

              return (
                <div key={step.id} className="fc-card px-3.5 py-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      {step.status === "passed" ? (
                        <CheckCircle2 className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
                      ) : step.status === "failed" ? (
                        <XCircle className="h-3.5 w-3.5 text-[var(--fc-rose)]" />
                      ) : (
                        <Clock className="h-3.5 w-3.5 text-[var(--fc-blue)]" />
                      )}
                      <StatusBadge value={step.kind} />
                      <span className="text-xs font-medium">{step.summary}</span>
                    </div>

                    <div className="flex flex-wrap items-center gap-2">
                      {isReview && (
                        <span
                          className="fc-pill fc-pill-emerald"
                          title="Independent Reviewer receives zero lessons by construction"
                        >
                          <ShieldOff className="h-3 w-3" />
                          0 Lessons · Isolated Reviewer
                        </span>
                      )}
                      {isCodingOrFix && injected.length > 0 && (
                        <span className="fc-pill fc-pill-accent fc-mono">
                          <BookOpen className="h-3 w-3" />
                          {injected.join(", ")}
                        </span>
                      )}
                      <span className="fc-mono inline-flex items-center gap-1 text-[11px] text-[var(--fc-text-muted)]">
                        {step.status === "running" ? (
                          <span className="fc-live-dot inline-block h-1.5 w-1.5 rounded-full bg-[var(--fc-blue)]" />
                        ) : null}
                        {formatDurationMs(stepDurationMs)}
                      </span>
                      {hasDetails && (
                        <button
                          type="button"
                          onClick={() => onToggleStep(step.id)}
                          className="fc-btn !px-1.5 !py-0.5 !text-[11px]"
                        >
                          {isExpanded ? (
                            <ChevronDown className="h-3 w-3" />
                          ) : (
                            <ChevronRight className="h-3 w-3" />
                          )}
                          <span>Logs/Diff</span>
                        </button>
                      )}
                    </div>
                  </div>

                  {hasDetails && isExpanded && (
                    <div className="mt-2.5 space-y-2">
                      {step.output_excerpt ? (
                        <pre className="fc-panel-muted m-0 overflow-x-auto p-2.5 text-[11px] leading-relaxed">
                          {step.output_excerpt}
                        </pre>
                      ) : null}
                      {step.diff_excerpt ? (
                        <pre className="fc-panel-muted m-0 overflow-x-auto p-2.5 text-[11px] leading-relaxed">
                          {renderHighlightedDiff(step.diff_excerpt)}
                        </pre>
                      ) : null}
                    </div>
                  )}

                  {idx === lastReviewIdx &&
                    renderInlineFindings(round.findings, round.roundNum)}
                </div>
              );
            })}

            {lastReviewIdx === -1 &&
              renderInlineFindings(round.findings, round.roundNum)}
          </div>
        </div>
      )}
    </section>
  );
}
