import {
  BookOpen,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  GitBranch,
  GitPullRequest,
  ShieldOff,
  XCircle,
} from "lucide-react";
import { useEffect, useState } from "react";
import { apiClient, type RunDetail, type RunRecord } from "../api/client";
import { CopyCommand } from "../components/CopyCommand";
import { StatusBadge } from "../components/StatusBadge";

interface RunsViewProps {
  runs: RunRecord[];
  selectedRunId: string | null;
  onSelectRun: (runId: string) => void;
  onSelectSpec: (specId: string) => void;
}

export function RunsView({
  runs,
  selectedRunId,
  onSelectRun,
  onSelectSpec,
}: RunsViewProps) {
  const activeId = selectedRunId ?? runs[0]?.id ?? null;
  const [detail, setDetail] = useState<RunDetail | null>(null);
  const [expandedSteps, setExpandedSteps] = useState<Record<string, boolean>>({});

  useEffect(() => {
    if (!activeId) {
      setDetail(null);
      return;
    }
    let cancelled = false;
    void apiClient
      .getRun(activeId)
      .then((data) => {
        if (!cancelled) setDetail(data);
      })
      .catch(() => {
        if (!cancelled) setDetail(null);
      });
    return () => {
      cancelled = true;
    };
  }, [activeId, runs]);

  const toggleStep = (stepId: string) => {
    setExpandedSteps((prev) => ({ ...prev, [stepId]: !prev[stepId] }));
  };

  if (runs.length === 0) {
    return (
      <div className="fc-panel p-10 text-center text-xs text-[var(--fc-text-muted)]">
        No execution runs recorded yet. Mark a Spec ready and run{" "}
        <code className="fc-mono">forgecruise run once</code>.
      </div>
    );
  }

  return (
    <div className="grid gap-4 lg:grid-cols-[300px_1fr]">
      {/* Left Run Selector */}
      <aside className="fc-panel overflow-hidden">
        <header className="fc-hairline-b flex items-center justify-between px-3.5 py-2.5">
          <span className="text-xs font-semibold">Execution Runs</span>
          <span className="fc-pill fc-pill-neutral fc-mono">{runs.length}</span>
        </header>
        <div className="divide-y divide-[var(--fc-border)]">
          {runs.map((run) => {
            const isSelected = run.id === activeId;
            const totalMs =
              (run.coding_ms ?? 0) +
              (run.review_ms ?? 0) +
              (run.autofix_ms ?? 0) +
              (run.verify_ms ?? 0);
            return (
              <button
                key={run.id}
                type="button"
                onClick={() => onSelectRun(run.id)}
                className={`flex w-full cursor-pointer flex-col gap-1.5 border-0 px-3.5 py-3 text-left transition-colors ${
                  isSelected
                    ? "bg-[var(--fc-surface-muted)]"
                    : "bg-transparent hover:bg-[var(--fc-surface-muted)]"
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="fc-mono text-xs font-semibold">{run.id}</span>
                  <StatusBadge value={run.phase} />
                </div>
                <div className="flex items-center justify-between text-[11px] text-[var(--fc-text-secondary)]">
                  <span className="fc-mono font-medium">{run.spec_id}</span>
                  <span className="fc-mono">
                    rounds {run.autofix_round ?? 0}/{run.max_autofix_rounds ?? 2}
                  </span>
                </div>
                <div className="flex items-center justify-between text-[11px] text-[var(--fc-text-muted)]">
                  <span className="fc-mono truncate">{run.target_branch}</span>
                  <span className="fc-mono">{totalMs}ms</span>
                </div>
              </button>
            );
          })}
        </div>
      </aside>

      {/* Right Timeline & Findings Inspector */}
      <section className="space-y-4">
        {detail ? (
          <>
            {/* Run Summary Card */}
            <div className="fc-panel space-y-3 p-4">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="fc-mono m-0 text-sm font-semibold">
                      {detail.id}
                    </h2>
                    <button
                      type="button"
                      onClick={() => onSelectSpec(detail.spec_id)}
                      className="fc-btn !px-2 !py-0.5 fc-mono !text-xs"
                    >
                      {detail.spec_id}
                    </button>
                    <StatusBadge value={detail.phase} />
                    {detail.needs_human_gate ? (
                      <StatusBadge value={detail.needs_human_gate} variant="gate" />
                    ) : null}
                  </div>
                  <div className="mt-1.5 flex flex-wrap items-center gap-3 text-xs text-[var(--fc-text-secondary)]">
                    <span className="fc-mono inline-flex items-center gap-1">
                      <GitBranch className="h-3.5 w-3.5 opacity-70" />
                      {detail.branch_name} → {detail.target_branch}
                    </span>
                    {detail.pr_number ? (
                      <span className="fc-mono inline-flex items-center gap-1">
                        <GitPullRequest className="h-3.5 w-3.5 opacity-70" />
                        PR #{detail.pr_number}
                        {detail.pr_approved ? " (approved)" : ""}
                      </span>
                    ) : null}
                    {detail.head_sha ? (
                      <span className="fc-mono text-[var(--fc-text-muted)]">
                        HEAD {detail.head_sha.slice(0, 8)}
                      </span>
                    ) : null}
                  </div>
                </div>

                {/* Stage Latency Breakdown */}
                <div className="flex flex-wrap gap-1.5 text-[11px]">
                  <span className="fc-pill fc-pill-neutral fc-mono">
                    coding {detail.coding_ms ?? 0}ms
                  </span>
                  <span className="fc-pill fc-pill-neutral fc-mono">
                    review {detail.review_ms ?? 0}ms
                  </span>
                  <span className="fc-pill fc-pill-neutral fc-mono">
                    autofix {detail.autofix_ms ?? 0}ms
                  </span>
                  <span className="fc-pill fc-pill-neutral fc-mono">
                    verify {detail.verify_ms ?? 0}ms
                  </span>
                </div>
              </div>

              {detail.status_reason && (
                <div className="text-xs text-[var(--fc-text-secondary)]">
                  {detail.status_reason}
                </div>
              )}

              {detail.suggested_cli && (
                <CopyCommand command={detail.suggested_cli} />
              )}
            </div>

            {/* Multi-Round Execution Timeline */}
            <div className="fc-panel overflow-hidden">
              <header className="fc-hairline-b flex items-center justify-between px-4 py-2.5">
                <span className="text-xs font-semibold">
                  Multi-Round Execution Timeline
                </span>
                <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                  {detail.steps?.length ?? 0} step(s)
                </span>
              </header>

              <div className="divide-y divide-[var(--fc-border)]">
                {(detail.steps ?? []).map((step) => {
                  const hasDetails = Boolean(
                    step.output_excerpt || step.diff_excerpt,
                  );
                  const isExpanded = Boolean(expandedSteps[step.id]);
                  const isReview = step.kind === "review";
                  const isCodingOrFix =
                    step.kind === "coding" || step.kind === "autofix";
                  const injected = step.lessons_injected ?? [];

                  return (
                    <div key={step.id} className="px-4 py-3">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-2">
                          {step.status === "passed" ? (
                            <CheckCircle2 className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
                          ) : step.status === "failed" ? (
                            <XCircle className="h-3.5 w-3.5 text-[var(--fc-rose)]" />
                          ) : (
                            <Clock className="h-3.5 w-3.5 text-[var(--fc-blue)]" />
                          )}
                          <span className="fc-pill fc-pill-neutral fc-mono">
                            r{step.round_num ?? 0}
                          </span>
                          <StatusBadge value={step.kind} />
                          <span className="text-xs font-medium">
                            {step.summary}
                          </span>
                        </div>

                        <div className="flex items-center gap-2">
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
                            <span className="fc-pill fc-pill-blue fc-mono">
                              <BookOpen className="h-3 w-3" />
                              {injected.join(", ")}
                            </span>
                          )}
                          <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                            {step.duration_ms ?? 0}ms
                          </span>
                          {hasDetails && (
                            <button
                              type="button"
                              onClick={() => toggleStep(step.id)}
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
                              {step.diff_excerpt}
                            </pre>
                          ) : null}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>

            {/* Independent Review Findings */}
            <div className="fc-panel overflow-hidden">
              <header className="fc-hairline-b flex items-center justify-between px-4 py-2.5">
                <span className="text-xs font-semibold">
                  Independent Review Findings
                </span>
                <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                  {detail.findings?.length ?? 0} finding(s)
                </span>
              </header>

              {!detail.findings || detail.findings.length === 0 ? (
                <div className="p-4 text-xs text-[var(--fc-text-muted)]">
                  Zero findings reported across review rounds.
                </div>
              ) : (
                <div className="divide-y divide-[var(--fc-border)]">
                  {detail.findings.map((finding) => (
                    <div key={finding.id} className="space-y-1 px-4 py-3">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="fc-pill fc-pill-neutral fc-mono">
                          r{finding.round_num}
                        </span>
                        <StatusBadge
                          value={finding.severity}
                          variant="severity"
                        />
                        <span className="fc-pill fc-pill-neutral">
                          {finding.category}
                        </span>
                        {finding.file_path ? (
                          <code className="fc-mono text-xs text-[var(--fc-text-secondary)]">
                            {finding.file_path}
                            {finding.line ? `:${finding.line}` : ""}
                          </code>
                        ) : null}
                      </div>
                      <div className="text-xs font-semibold">
                        {finding.title}
                      </div>
                      {finding.detail ? (
                        <div className="text-xs text-[var(--fc-text-secondary)]">
                          {finding.detail}
                        </div>
                      ) : null}
                    </div>
                  ))}
                </div>
              )}
            </div>
          </>
        ) : (
          <div className="fc-panel p-8 text-center text-xs text-[var(--fc-text-muted)]">
            Loading run details...
          </div>
        )}
      </section>
    </div>
  );
}
