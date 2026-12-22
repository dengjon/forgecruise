import {
  BookOpen,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Cpu,
  FolderGit2,
  GitBranch,
  GitPullRequest,
  Laptop,
  Server,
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
  selectedRunProjectId?: string | null;
  showProjectBadge?: boolean;
  onSelectRun: (runId: string, projectId?: string | null) => void;
  onSelectSpec: (specId: string, projectId?: string | null) => void;
}

function renderRunStageBadge(run: RunRecord) {
  const stage = run.stage ?? "full";
  const host = run.executor_host ?? null;

  if (stage === "dispatch") {
    return (
      <span className="fc-pill fc-pill-blue fc-mono !text-[10px]">
        <Laptop className="h-2.5 w-2.5" />
        {host ? `Local Dispatch · ${host}` : "Local Dispatch"}
      </span>
    );
  }
  if (stage === "converge") {
    return (
      <span className="fc-pill fc-pill-accent fc-mono !text-[10px]">
        <Server className="h-2.5 w-2.5" />
        {host ? `Shared Converge · ${host}` : "Shared Converge"}
      </span>
    );
  }
  if (host) {
    return (
      <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
        <Server className="h-2.5 w-2.5" />
        {host}
      </span>
    );
  }
  return null;
}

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

export function RunsView({
  runs,
  selectedRunId,
  selectedRunProjectId = null,
  showProjectBadge = false,
  onSelectRun,
  onSelectSpec,
}: RunsViewProps) {
  const activeRun =
    runs.find(
      (r) =>
        r.id === selectedRunId &&
        (!selectedRunProjectId || r.project_id === selectedRunProjectId),
    ) ??
    runs.find((r) => r.id === selectedRunId) ??
    runs[0] ??
    null;

  const activeId = activeRun?.id ?? null;
  const activeProject = activeRun?.project_id ?? selectedRunProjectId ?? null;
  const [rawDetail, setRawDetail] = useState<RunDetail | null>(null);
  const [expandedSteps, setExpandedSteps] = useState<Record<string, boolean>>({});
  const detail =
    rawDetail &&
    rawDetail.id === activeId &&
    (!activeProject || rawDetail.project_id === activeProject)
      ? rawDetail
      : null;

  useEffect(() => {
    if (!activeId) {
      setRawDetail(null);
      return;
    }
    let cancelled = false;
    void apiClient
      .getRun(activeId, activeProject || undefined)
      .then((data) => {
        if (!cancelled) setRawDetail(data);
      })
      .catch(() => {
        if (!cancelled) setRawDetail(null);
      });
    return () => {
      cancelled = true;
    };
  }, [activeId, activeProject, runs]);

  const toggleStep = (stepId: string) => {
    setExpandedSteps((prev) => ({ ...prev, [stepId]: !prev[stepId] }));
  };

  if (runs.length === 0) {
    return (
      <div className="fc-panel p-10 text-center text-xs text-[var(--fc-text-muted)]">
        No execution runs recorded yet for the active filter. Mark a Spec ready and run{" "}
        <code className="fc-mono">forgecruise run once</code>.
      </div>
    );
  }

  const codingMs = detail?.coding_ms ?? 0;
  const reviewMs = detail?.review_ms ?? 0;
  const autofixMs = detail?.autofix_ms ?? 0;
  const verifyMs = detail?.verify_ms ?? 0;
  const totalDetailMs = Math.max(codingMs + reviewMs + autofixMs + verifyMs, 1);

  return (
    <div className="grid gap-4 lg:grid-cols-[310px_1fr]">
      {/* Left Run Selector */}
      <aside className="fc-panel overflow-hidden self-start">
        <header className="fc-hairline-b flex items-center justify-between px-3.5 py-2.5">
          <span className="text-xs font-semibold">Execution Runs</span>
          <span className="fc-pill fc-pill-neutral fc-mono">{runs.length}</span>
        </header>
        <div className="divide-y divide-[var(--fc-border)]">
          {runs.map((run) => {
            const isSelected =
              run.id === activeId &&
              (!activeProject || run.project_id === activeProject);
            const cMs = run.coding_ms ?? 0;
            const rMs = run.review_ms ?? 0;
            const aMs = run.autofix_ms ?? 0;
            const vMs = run.verify_ms ?? 0;
            const totalMs = cMs + rMs + aMs + vMs;
            const denom = Math.max(totalMs, 1);
            return (
              <button
                key={`${run.project_id ?? "default"}:${run.id}`}
                type="button"
                onClick={() => onSelectRun(run.id, run.project_id)}
                className={`flex w-full cursor-pointer flex-col gap-1.5 border-0 border-l-2 px-3.5 py-3 text-left transition-colors ${
                  isSelected
                    ? "border-l-[var(--fc-accent)] bg-[var(--fc-surface-muted)]"
                    : "border-l-transparent bg-transparent hover:bg-[var(--fc-surface-recessed)]"
                }`}
              >
                <div className="flex flex-wrap items-center justify-between gap-1.5">
                  <div className="flex flex-wrap items-center gap-1">
                    {showProjectBadge && run.project_id ? (
                      <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
                        {run.project_id}
                      </span>
                    ) : null}
                    <span className="fc-mono text-xs font-semibold">{run.id}</span>
                  </div>
                  <StatusBadge value={run.phase} />
                </div>
                <div className="flex items-center justify-between text-[11px] text-[var(--fc-text-secondary)]">
                  <span className="fc-mono font-medium">{run.spec_id}</span>
                  <span className="fc-mono">
                    rounds {run.autofix_round ?? 0}/{run.max_autofix_rounds ?? 2}
                  </span>
                </div>
                {(run.stage && run.stage !== "full") || run.executor_host ? (
                  <div className="flex flex-wrap items-center gap-1">
                    {renderRunStageBadge(run)}
                  </div>
                ) : null}
                <div className="flex items-center justify-between text-[11px] text-[var(--fc-text-muted)]">
                  <span className="fc-mono truncate">{run.target_branch}</span>
                  <span className="fc-mono">{totalMs}ms</span>
                </div>
                {totalMs > 0 && (
                  <div className="fc-meter-track mt-0.5 !h-1">
                    {cMs > 0 && (
                      <div
                        style={{
                          width: `${(cMs / denom) * 100}%`,
                          backgroundColor: "var(--fc-accent)",
                        }}
                      />
                    )}
                    {rMs > 0 && (
                      <div
                        style={{
                          width: `${(rMs / denom) * 100}%`,
                          backgroundColor: "var(--fc-emerald)",
                        }}
                      />
                    )}
                    {aMs > 0 && (
                      <div
                        style={{
                          width: `${(aMs / denom) * 100}%`,
                          backgroundColor: "var(--fc-amber)",
                        }}
                      />
                    )}
                    {vMs > 0 && (
                      <div
                        style={{
                          width: `${(vMs / denom) * 100}%`,
                          backgroundColor: "var(--fc-blue)",
                        }}
                      />
                    )}
                  </div>
                )}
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
            <div className="fc-panel space-y-3.5 p-4">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    {(showProjectBadge || detail.project_id) && detail.project_id ? (
                      <span className="fc-pill fc-pill-neutral fc-mono">
                        <FolderGit2 className="h-3 w-3 opacity-70" />
                        {detail.project_id}
                      </span>
                    ) : null}
                    <h2 className="fc-mono m-0 text-sm font-semibold">
                      {detail.id}
                    </h2>
                    <button
                      type="button"
                      onClick={() => onSelectSpec(detail.spec_id, detail.project_id)}
                      className="fc-btn !px-2 !py-0.5 fc-mono !text-xs"
                    >
                      {detail.spec_id}
                    </button>
                    <StatusBadge value={detail.phase} />
                    {renderRunStageBadge(detail)}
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
                  {(detail.ade_provider ||
                    detail.ade_workspace_ref ||
                    detail.coding_session_ref) && (
                    <div className="mt-2 flex flex-wrap items-center gap-1.5">
                      {detail.ade_provider ? (
                        <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
                          <Cpu className="h-2.5 w-2.5" />
                          ADE: {detail.ade_provider}
                        </span>
                      ) : null}
                      {detail.ade_workspace_ref ? (
                        <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
                          ws: {detail.ade_workspace_ref}
                        </span>
                      ) : null}
                      {detail.coding_session_ref ? (
                        <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
                          session: {detail.coding_session_ref}
                        </span>
                      ) : null}
                    </div>
                  )}
                </div>

                {/* Segmented Stage Latency Breakdown */}
                <div className="min-w-[240px] flex-1 max-w-sm space-y-1.5 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2">
                  <div className="flex items-center justify-between text-[11px] text-[var(--fc-text-muted)]">
                    <span>Stage Latency Split</span>
                    <span className="fc-mono font-medium text-[var(--fc-text)]">
                      {codingMs + reviewMs + autofixMs + verifyMs}ms
                    </span>
                  </div>
                  <div className="fc-meter-track !h-2">
                    {codingMs > 0 && (
                      <div
                        title={`coding ${codingMs}ms`}
                        style={{
                          width: `${(codingMs / totalDetailMs) * 100}%`,
                          backgroundColor: "var(--fc-accent)",
                        }}
                      />
                    )}
                    {reviewMs > 0 && (
                      <div
                        title={`review ${reviewMs}ms`}
                        style={{
                          width: `${(reviewMs / totalDetailMs) * 100}%`,
                          backgroundColor: "var(--fc-emerald)",
                        }}
                      />
                    )}
                    {autofixMs > 0 && (
                      <div
                        title={`autofix ${autofixMs}ms`}
                        style={{
                          width: `${(autofixMs / totalDetailMs) * 100}%`,
                          backgroundColor: "var(--fc-amber)",
                        }}
                      />
                    )}
                    {verifyMs > 0 && (
                      <div
                        title={`verify ${verifyMs}ms`}
                        style={{
                          width: `${(verifyMs / totalDetailMs) * 100}%`,
                          backgroundColor: "var(--fc-blue)",
                        }}
                      />
                    )}
                  </div>
                  <div className="fc-mono flex flex-wrap gap-x-3 gap-y-0.5 text-[10.5px] text-[var(--fc-text-secondary)]">
                    <span className="inline-flex items-center gap-1">
                      <span className="h-1.5 w-1.5 rounded-full bg-[var(--fc-accent)]" />
                      coding {codingMs}ms
                    </span>
                    <span className="inline-flex items-center gap-1">
                      <span className="h-1.5 w-1.5 rounded-full bg-[var(--fc-emerald)]" />
                      review {reviewMs}ms
                    </span>
                    <span className="inline-flex items-center gap-1">
                      <span className="h-1.5 w-1.5 rounded-full bg-[var(--fc-amber)]" />
                      autofix {autofixMs}ms
                    </span>
                    <span className="inline-flex items-center gap-1">
                      <span className="h-1.5 w-1.5 rounded-full bg-[var(--fc-blue)]" />
                      verify {verifyMs}ms
                    </span>
                  </div>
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

            {/* Multi-Round Execution Timeline with Vertical Rail */}
            <div className="fc-panel overflow-hidden">
              <header className="fc-hairline-b flex items-center justify-between px-4 py-2.5">
                <span className="text-xs font-semibold">
                  Multi-Round Execution Timeline
                </span>
                <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                  {detail.steps?.length ?? 0} step(s)
                </span>
              </header>

              <div className="p-4">
                <div className="relative ml-2.5 space-y-3 border-l-2 border-[var(--fc-border)] pl-5">
                  {(detail.steps ?? []).map((step) => {
                    const hasDetails = Boolean(
                      step.output_excerpt || step.diff_excerpt,
                    );
                    const isExpanded = Boolean(expandedSteps[step.id]);
                    const isReview = step.kind === "review";
                    const isCodingOrFix =
                      step.kind === "coding" || step.kind === "autofix";
                    const injected = step.lessons_injected ?? [];

                    const nodeRingColor =
                      step.status === "passed"
                        ? "var(--fc-emerald)"
                        : step.status === "failed"
                          ? "var(--fc-rose)"
                          : "var(--fc-blue)";

                    return (
                      <div key={step.id} className="relative">
                        {/* Vertical Rail Node */}
                        <span
                          className="absolute -left-[27px] top-3.5 flex h-3 w-3 items-center justify-center rounded-full border-2 bg-[var(--fc-surface)]"
                          style={{ borderColor: nodeRingColor }}
                        />

                        <div className="fc-card px-3.5 py-2.5">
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
                                <span className="fc-pill fc-pill-accent fc-mono">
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
                                  {renderHighlightedDiff(step.diff_excerpt)}
                                </pre>
                              ) : null}
                            </div>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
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
