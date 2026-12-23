import {
  Clock,
  Cpu,
  ExternalLink,
  FileCode2,
  FolderGit2,
  GitBranch,
  GitPullRequest,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import {
  apiClient,
  type RunDetail,
  type RunRecord,
  type TimelineStep,
} from "../api/client";
import { ChangedFilesPanel } from "../components/ChangedFilesPanel";
import { CopyCommand } from "../components/CopyCommand";
import { EvidenceBriefCard } from "../components/EvidenceBriefCard";
import { RunRoundCard } from "../components/RunRoundCard";
import {
  RunSidebar,
  computeRunDisplayDurationMs,
  renderRunStageBadge,
  type RunPhaseFilter,
} from "../components/RunSidebar";
import { StatusBadge } from "../components/StatusBadge";
import {
  buildWaterfallSegments,
  effectiveStepDurationMs,
  groupTimelineByRound,
  type RoundGroup,
} from "../utils/convergence";
import {
  formatDurationMs,
  formatRelativeTime,
  isSafeHttpUrl,
} from "../utils/format";
import { isLiveRun } from "../utils/specPartitions";

interface RunsViewProps {
  runs: RunRecord[];
  selectedRunId: string | null;
  selectedRunProjectId?: string | null;
  showProjectBadge?: boolean;
  onSelectRun: (runId: string, projectId?: string | null) => void;
  onSelectSpec: (specId: string, projectId?: string | null) => void;
}

type InspectorTab = "timeline" | "files";

const STAGE_COLOR: Record<TimelineStep["kind"], string> = {
  coding: "var(--fc-accent)",
  review: "var(--fc-emerald)",
  autofix: "var(--fc-amber)",
  verify: "var(--fc-blue)",
  merge: "var(--fc-emerald)",
  recovery: "var(--fc-rose)",
  path_check: "var(--fc-text-muted)",
  pr_sync: "var(--fc-text-muted)",
};

function matchesPhaseFilter(run: RunRecord, filter: RunPhaseFilter): boolean {
  switch (filter) {
    case "all":
      return true;
    case "live":
      return isLiveRun(run);
    case "needs_human":
      return run.phase === "needs_human";
    case "merged":
      return run.phase === "merged";
    case "aborted":
      return run.phase === "aborted";
  }
}

function matchesRunQuery(run: RunRecord, rawQuery: string): boolean {
  const query = rawQuery.trim().toLowerCase();
  if (!query) return true;
  const normalizedNum = query.startsWith("#") ? query.slice(1) : query;
  const haystacks = [
    run.id,
    run.spec_id,
    run.target_branch,
    run.branch_name,
    run.project_id ?? "",
    run.executor_host ?? "",
    run.pr_number != null ? String(run.pr_number) : "",
    run.pr_number != null ? `#${run.pr_number}` : "",
  ];
  return haystacks.some(
    (value) =>
      value.toLowerCase().includes(query) ||
      (normalizedNum.length > 0 &&
        run.pr_number != null &&
        String(run.pr_number) === normalizedNum),
  );
}

export function RunsView({
  runs,
  selectedRunId,
  selectedRunProjectId = null,
  showProjectBadge = false,
  onSelectRun,
  onSelectSpec,
}: RunsViewProps) {
  const [searchQuery, setSearchQuery] = useState("");
  const [phaseFilter, setPhaseFilter] = useState<RunPhaseFilter>("all");
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("timeline");
  const [unresolvedOnly, setUnresolvedOnly] = useState(false);
  const [rawDetail, setRawDetail] = useState<RunDetail | null>(null);
  const [expandedSteps, setExpandedSteps] = useState<Record<string, boolean>>(
    {},
  );
  const [expandedFindings, setExpandedFindings] = useState<
    Record<string, boolean>
  >({});
  const [roundOverrides, setRoundOverrides] = useState<Record<string, boolean>>(
    {},
  );
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  const filteredRuns = useMemo(
    () =>
      runs.filter(
        (run) =>
          matchesPhaseFilter(run, phaseFilter) &&
          matchesRunQuery(run, searchQuery),
      ),
    [runs, phaseFilter, searchQuery],
  );

  const activeRun =
    runs.find(
      (r) =>
        r.id === selectedRunId &&
        (!selectedRunProjectId || r.project_id === selectedRunProjectId),
    ) ??
    runs.find((r) => r.id === selectedRunId) ??
    filteredRuns[0] ??
    runs[0] ??
    null;

  const activeId = activeRun?.id ?? null;
  const activeProject = activeRun?.project_id ?? selectedRunProjectId ?? null;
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

  const hasLiveExecution = useMemo(() => {
    if (runs.some((run) => isLiveRun(run))) return true;
    if (detail && isLiveRun(detail)) return true;
    return Boolean(detail?.steps?.some((step) => step.status === "running"));
  }, [runs, detail]);

  useEffect(() => {
    if (!hasLiveExecution) return;
    setNowMs(Date.now());
    const timer = window.setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => window.clearInterval(timer);
  }, [hasLiveExecution]);

  const roundGroups = useMemo<RoundGroup[]>(() => {
    if (!detail) return [];
    return groupTimelineByRound(
      detail.steps ?? [],
      detail.findings ?? [],
      nowMs,
    );
  }, [detail, nowMs]);

  const latestRoundNum =
    roundGroups.length > 0
      ? roundGroups[roundGroups.length - 1].roundNum
      : 0;

  const isRoundExpanded = (round: RoundGroup): boolean => {
    const key = `${activeId ?? "none"}:${round.roundNum}`;
    if (key in roundOverrides) {
      return roundOverrides[key];
    }
    return (
      round.roundNum === latestRoundNum ||
      round.status === "running" ||
      round.status === "failed"
    );
  };

  const toggleRound = (round: RoundGroup) => {
    const key = `${activeId ?? "none"}:${round.roundNum}`;
    const current = isRoundExpanded(round);
    setRoundOverrides((prev) => ({ ...prev, [key]: !current }));
  };

  const toggleStep = (stepId: string) => {
    setExpandedSteps((prev) => ({ ...prev, [stepId]: !prev[stepId] }));
  };

  const toggleFinding = (findingId: string) => {
    setExpandedFindings((prev) => ({
      ...prev,
      [findingId]: !prev[findingId],
    }));
  };

  const stageTotals = useMemo(() => {
    let stepCoding = 0;
    let stepReview = 0;
    let stepAutofix = 0;
    let stepVerify = 0;
    for (const step of detail?.steps ?? []) {
      const ms = effectiveStepDurationMs(step, nowMs);
      if (step.kind === "coding") stepCoding += ms;
      else if (step.kind === "review") stepReview += ms;
      else if (step.kind === "autofix") stepAutofix += ms;
      else if (step.kind === "verify") stepVerify += ms;
    }
    return {
      codingMs: Math.max(detail?.coding_ms ?? 0, stepCoding),
      reviewMs: Math.max(detail?.review_ms ?? 0, stepReview),
      autofixMs: Math.max(detail?.autofix_ms ?? 0, stepAutofix),
      verifyMs: Math.max(detail?.verify_ms ?? 0, stepVerify),
    };
  }, [detail, nowMs]);

  const waterfallSegments = useMemo(() => {
    if (!detail) return [];
    return buildWaterfallSegments(detail.steps ?? [], stageTotals, nowMs);
  }, [detail, stageTotals, nowMs]);

  if (runs.length === 0) {
    return (
      <div className="fc-panel p-10 text-center text-xs text-[var(--fc-text-muted)]">
        No execution runs recorded yet for the active filter. Mark a Spec ready
        and run <code className="fc-mono">forgecruise run once</code>.
      </div>
    );
  }

  const detailLive = Boolean(
    detail &&
      (isLiveRun(detail) ||
        detail.steps?.some((step) => step.status === "running")),
  );

  const totalMonitorMs = detail
    ? computeRunDisplayDurationMs(detail, nowMs)
    : 0;
  const changedFiles = detail?.changed_files ?? [];
  const diffStats = detail?.diff_stats ?? [];
  const totalFindingsCount = detail?.findings?.length ?? 0;

  return (
    <div className="grid gap-4 lg:grid-cols-[320px_1fr]">
      <RunSidebar
        totalCount={runs.length}
        filteredRuns={filteredRuns}
        activeId={activeId}
        activeProject={activeProject}
        showProjectBadge={showProjectBadge}
        searchQuery={searchQuery}
        phaseFilter={phaseFilter}
        nowMs={nowMs}
        onSearchChange={setSearchQuery}
        onPhaseFilterChange={setPhaseFilter}
        onResetFilters={() => {
          setSearchQuery("");
          setPhaseFilter("all");
        }}
        onSelectRun={onSelectRun}
      />

      {/* Right Live Execution Monitor & Round Convergence Inspector */}
      <section className="min-w-0 space-y-4">
        {detail ? (
          <>
            <div className="fc-panel space-y-3.5 p-4">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="min-w-0 flex-1 space-y-1.5">
                  <div className="flex flex-wrap items-center gap-2">
                    {(showProjectBadge || detail.project_id) &&
                    detail.project_id ? (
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
                      onClick={() =>
                        onSelectSpec(detail.spec_id, detail.project_id)
                      }
                      className="fc-btn !px-2 !py-0.5 fc-mono !text-xs"
                    >
                      {detail.spec_id}
                    </button>
                    <StatusBadge value={detail.phase} />
                    {renderRunStageBadge(detail)}
                    {detail.needs_human_gate ? (
                      <StatusBadge
                        value={detail.needs_human_gate}
                        variant="gate"
                      />
                    ) : null}
                  </div>

                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-[var(--fc-text-secondary)]">
                    <span className="fc-mono inline-flex items-center gap-1">
                      <GitBranch className="h-3.5 w-3.5 opacity-70" />
                      {detail.branch_name} → {detail.target_branch}
                    </span>

                    {detail.pr_url && isSafeHttpUrl(detail.pr_url) ? (
                      <a
                        href={detail.pr_url}
                        target="_blank"
                        rel="noreferrer"
                        className="fc-mono inline-flex items-center gap-1 font-medium text-[var(--fc-accent)] no-underline hover:underline"
                      >
                        <GitPullRequest className="h-3.5 w-3.5" />
                        {detail.pr_number ? `PR #${detail.pr_number}` : "PR"}
                        {detail.pr_approved ? " (approved)" : ""}
                        <ExternalLink className="h-3 w-3 opacity-80" />
                      </a>
                    ) : detail.pr_number ? (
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

                    <button
                      type="button"
                      onClick={() => setInspectorTab("files")}
                      className="fc-mono inline-flex cursor-pointer items-center gap-1 border-0 bg-transparent p-0 text-xs text-[var(--fc-text-secondary)] hover:text-[var(--fc-accent)]"
                    >
                      <FileCode2 className="h-3.5 w-3.5 opacity-70" />
                      {changedFiles.length} changed file
                      {changedFiles.length === 1 ? "" : "s"}
                    </button>

                    {detail.started_at ? (
                      <span className="text-[var(--fc-text-muted)]">
                        Started {formatRelativeTime(detail.started_at, nowMs)}
                      </span>
                    ) : null}
                  </div>

                  {(detail.ade_provider ||
                    detail.ade_workspace_ref ||
                    detail.coding_session_ref) && (
                    <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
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

                <div className="flex shrink-0 flex-col items-end gap-1">
                  <span
                    data-testid="run-elapsed-timer"
                    className={`fc-pill fc-mono !text-xs ${
                      detailLive ? "fc-pill-blue" : "fc-pill-neutral"
                    }`}
                  >
                    {detailLive ? (
                      <span className="fc-live-dot inline-block h-1.5 w-1.5 rounded-full bg-[var(--fc-blue)]" />
                    ) : (
                      <Clock className="h-3 w-3 opacity-75" />
                    )}
                    {detailLive ? "Live · " : ""}
                    {formatDurationMs(totalMonitorMs)}
                  </span>
                  <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                    rounds {detail.autofix_round ?? 0}/
                    {detail.max_autofix_rounds ?? 2}
                  </span>
                </div>
              </div>

              <div
                data-testid="stage-latency-waterfall"
                className="space-y-1.5 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
                  <span className="font-medium text-[var(--fc-text-secondary)]">
                    Stage Latency Waterfall
                  </span>
                  <span className="fc-mono font-medium text-[var(--fc-text)]">
                    {formatDurationMs(
                      stageTotals.codingMs +
                        stageTotals.reviewMs +
                        stageTotals.autofixMs +
                        stageTotals.verifyMs || totalMonitorMs,
                    )}
                  </span>
                </div>

                {waterfallSegments.length > 0 ? (
                  <div
                    className="fc-meter-track !h-2.5"
                    role="img"
                    aria-label="Stage latency waterfall across execution rounds"
                  >
                    {waterfallSegments.map((seg) => (
                      <div
                        key={seg.id}
                        data-waterfall-step={seg.kind}
                        title={`${seg.label} · ${formatDurationMs(seg.durationMs)}`}
                        className={
                          seg.status === "running" ? "fc-live-dot" : undefined
                        }
                        style={{
                          width: `${Math.max(seg.percent, 2)}%`,
                          backgroundColor: STAGE_COLOR[seg.kind],
                        }}
                      />
                    ))}
                  </div>
                ) : (
                  <div className="fc-meter-track !h-2.5" />
                )}

                <div className="fc-mono flex flex-wrap gap-x-3.5 gap-y-1 text-[10.5px] text-[var(--fc-text-secondary)]">
                  <span className="inline-flex items-center gap-1">
                    <span className="h-1.5 w-1.5 rounded-full bg-[var(--fc-accent)]" />
                    coding {formatDurationMs(stageTotals.codingMs)}
                  </span>
                  <span className="inline-flex items-center gap-1">
                    <span className="h-1.5 w-1.5 rounded-full bg-[var(--fc-emerald)]" />
                    review {formatDurationMs(stageTotals.reviewMs)}
                  </span>
                  <span className="inline-flex items-center gap-1">
                    <span className="h-1.5 w-1.5 rounded-full bg-[var(--fc-amber)]" />
                    autofix {formatDurationMs(stageTotals.autofixMs)}
                  </span>
                  <span className="inline-flex items-center gap-1">
                    <span className="h-1.5 w-1.5 rounded-full bg-[var(--fc-blue)]" />
                    verify {formatDurationMs(stageTotals.verifyMs)}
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

            {detail.evidence_brief && (
              <EvidenceBriefCard
                brief={detail.evidence_brief}
                diffStats={diffStats}
                onOpenFiles={() => setInspectorTab("files")}
              />
            )}

            <div className="fc-panel overflow-hidden">
              <header className="fc-hairline-b flex flex-wrap items-center justify-between gap-2 px-4 py-2.5">
                <div className="flex flex-wrap items-center gap-3">
                  <span className="text-xs font-semibold">
                    Multi-Round Execution Timeline
                  </span>

                  <div
                    role="tablist"
                    aria-label="Run inspector sections"
                    className="flex items-center gap-1 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-0.5"
                  >
                    <button
                      type="button"
                      role="tab"
                      aria-selected={inspectorTab === "timeline"}
                      onClick={() => setInspectorTab("timeline")}
                      className={`cursor-pointer rounded-md border px-2.5 py-0.5 text-[11px] font-medium transition-colors ${
                        inspectorTab === "timeline"
                          ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)]"
                          : "border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                      }`}
                    >
                      Round Timeline
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={inspectorTab === "files"}
                      onClick={() => setInspectorTab("files")}
                      className={`cursor-pointer rounded-md border px-2.5 py-0.5 text-[11px] font-medium transition-colors ${
                        inspectorTab === "files"
                          ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)]"
                          : "border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                      }`}
                    >
                      Changed Files ({changedFiles.length})
                    </button>
                  </div>
                </div>

                {inspectorTab === "timeline" && (
                  <div className="flex flex-wrap items-center gap-2.5">
                    {totalFindingsCount > 0 && (
                      <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-[var(--fc-text-secondary)] select-none">
                        <input
                          type="checkbox"
                          checked={unresolvedOnly}
                          onChange={(e) => setUnresolvedOnly(e.target.checked)}
                          className="accent-[var(--fc-accent)]"
                        />
                        <span>Unresolved / Recurred only</span>
                      </label>
                    )}
                    <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                      {roundGroups.length} round
                      {roundGroups.length === 1 ? "" : "s"} ·{" "}
                      {detail.steps?.length ?? 0} step(s)
                    </span>
                  </div>
                )}
              </header>

              {inspectorTab === "files" ? (
                <ChangedFilesPanel
                  changedFiles={changedFiles}
                  diffStats={diffStats}
                  findings={detail.findings ?? []}
                  structuralDiff={detail.structural_diff ?? null}
                />
              ) : (
                <div className="space-y-3 p-4">
                  {roundGroups.length === 0 ? (
                    <div className="py-6 text-center text-xs text-[var(--fc-text-muted)]">
                      No timeline steps recorded yet.
                    </div>
                  ) : (
                    roundGroups.map((round) => (
                      <RunRoundCard
                        key={round.roundNum}
                        round={round}
                        open={isRoundExpanded(round)}
                        unresolvedOnly={unresolvedOnly}
                        nowMs={nowMs}
                        expandedSteps={expandedSteps}
                        expandedFindings={expandedFindings}
                        onToggleRound={() => toggleRound(round)}
                        onToggleStep={toggleStep}
                        onToggleFinding={toggleFinding}
                      />
                    ))
                  )}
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
