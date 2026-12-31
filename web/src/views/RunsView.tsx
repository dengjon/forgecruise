import {
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  ExternalLink,
  FileCode2,
  FolderGit2,
  GitBranch,
  GitPullRequest,
  RefreshCw,
  Search,
  ShieldOff,
  XCircle,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import {
  apiClient,
  type ReviewFinding,
  type RunDetail,
  type RunRecord,
  type TimelineStep,
} from "../api/client";
import {
  BoundaryIntegrityTelemetry,
  FindingCategoryBadge,
} from "../components/BoundarySignals";
import { CopyCommand } from "../components/CopyCommand";
import { ResearchSignalsPanel } from "../components/ResearchSignals";
import { AdeContextBadges, RunStageBadge } from "../components/StageBadges";
import { StatusBadge } from "../components/StatusBadge";
import {
  computeElapsedMs,
  formatDurationMs,
  formatRelativeTime,
  isSafeHttpUrl,
} from "../utils/format";
import { isLiveRun } from "../utils/specPartitions";
import {
  buildWaterfallSegments,
  effectiveStepDurationMs,
  groupTimelineByRound,
  isFilteredDisposition,
  isUnresolvedOrRecurred,
  type FindingDelta,
  type RoundGroup,
} from "../utils/timeline";

interface RunsViewProps {
  runs: RunRecord[];
  selectedRunId: string | null;
  selectedRunProjectId?: string | null;
  showProjectBadge?: boolean;
  defaultMaxAutofixRounds?: number | null;
  runEventRevisions?: Record<string, number>;
  resetRevision?: number;
  onSelectRun: (runId: string, projectId?: string | null) => void;
  onSelectSpec: (specId: string, projectId?: string | null) => void;
}

type RunPhaseFilter = "all" | "live" | "needs_human" | "merged" | "aborted";
type InspectorTab = "timeline" | "files";

const PHASE_FILTERS: Array<{ key: RunPhaseFilter; label: string }> = [
  { key: "all", label: "All" },
  { key: "live", label: "Live" },
  { key: "needs_human", label: "Needs You" },
  { key: "merged", label: "Merged" },
  { key: "aborted", label: "Aborted" },
];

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

const DELTA_BADGE: Record<FindingDelta, { label: string; className: string }> =
  {
    fixed: { label: "Fixed in next round", className: "fc-pill fc-pill-emerald" },
    recurred: { label: "Recurred", className: "fc-pill fc-pill-amber" },
    escalated: { label: "Escalated", className: "fc-pill fc-pill-rose" },
    new: { label: "New", className: "fc-pill fc-pill-blue" },
    open: { label: "Open", className: "fc-pill fc-pill-neutral" },
  };

const DISPOSITION_BADGE: Record<
  string,
  { label: string; className: string }
> = {
  refuted_by_verifier: {
    label: "Refuted by Verifier",
    className: "fc-pill fc-pill-neutral",
  },
  downgraded_out_of_scope: {
    label: "Downgraded OOS",
    className: "fc-pill fc-pill-neutral",
  },
};

function runScopeKey(projectId: string | null | undefined, runId: string): string {
  return `${projectId ?? "default"}:${runId}`;
}

function formatRoundsRatio(
  round: number | null | undefined,
  runMax: number | null | undefined,
  defaultMax: number | null | undefined,
): string {
  const current = round ?? 0;
  const max = runMax ?? defaultMax ?? null;
  return max != null ? `rounds ${current}/${max}` : `rounds ${current}`;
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

function computeRunDisplayDurationMs(
  run: Pick<
    RunRecord,
    | "coding_ms"
    | "review_ms"
    | "autofix_ms"
    | "verify_ms"
    | "phase"
    | "stage"
    | "started_at"
    | "finished_at"
  >,
  nowMs: number,
): number {
  const stageTotal =
    (run.coding_ms ?? 0) +
    (run.review_ms ?? 0) +
    (run.autofix_ms ?? 0) +
    (run.verify_ms ?? 0);
  if (isLiveRun(run as RunRecord)) {
    const elapsed = computeElapsedMs(run.started_at, nowMs);
    if (elapsed != null) {
      return Math.max(stageTotal, elapsed);
    }
  }
  return stageTotal;
}

function renderFindingRow(
  finding: ReviewFinding,
  isExpanded: boolean,
  onToggle: () => void,
) {
  const disposition = finding.disposition ?? "active";
  const isFiltered = isFilteredDisposition(disposition);
  const dispositionMeta =
    disposition !== "active" ? DISPOSITION_BADGE[disposition] : null;
  const delta = !isFiltered ? (finding.delta ?? null) : null;
  const deltaMeta = delta ? DELTA_BADGE[delta] : null;
  const previousSeverity = finding.previous_severity ?? null;

  return (
    <div
      key={finding.id}
      className={`rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] transition-colors ${
        isFiltered ? "opacity-75" : ""
      }`}
    >
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={isExpanded}
        className="flex w-full cursor-pointer flex-wrap items-center justify-between gap-2 border-0 bg-transparent px-3 py-2 text-left hover:bg-[var(--fc-surface-recessed)]"
      >
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          {isExpanded ? (
            <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[var(--fc-text-muted)]" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[var(--fc-text-muted)]" />
          )}
          <StatusBadge value={finding.severity} variant="severity" />
          <FindingCategoryBadge category={finding.category} />
          {finding.file_path ? (
            <code className="fc-mono text-[11px] text-[var(--fc-text-secondary)]">
              {finding.file_path}
              {finding.line ? `:${finding.line}` : ""}
            </code>
          ) : null}
          <span className="truncate text-xs font-medium text-[var(--fc-text)]">
            {finding.title}
          </span>
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          {deltaMeta ? (
            <span className={`${deltaMeta.className} !text-[10.5px]`}>
              {deltaMeta.label}
            </span>
          ) : null}
          {dispositionMeta ? (
            <span className={`${dispositionMeta.className} !text-[10.5px]`}>
              {dispositionMeta.label}
            </span>
          ) : null}
        </div>
      </button>

      {isExpanded && (
        <div className="fc-hairline-t space-y-2 bg-[var(--fc-surface-recessed)] px-3.5 py-2.5 text-xs">
          {finding.detail ? (
            <div className="text-[var(--fc-text-secondary)]">
              {finding.detail}
            </div>
          ) : null}

          {previousSeverity && delta === "escalated" ? (
            <div className="fc-mono text-[11px] text-[var(--fc-rose)]">
              Severity escalated: {previousSeverity} → {finding.severity}
            </div>
          ) : null}

          {finding.spec_clause ? (
            <div className="text-[11px] text-[var(--fc-text-secondary)]">
              <span className="font-medium text-[var(--fc-text-muted)]">
                Spec clause:{" "}
              </span>
              <span className="fc-mono">{finding.spec_clause}</span>
            </div>
          ) : null}

          {finding.evidence_trace ? (
            <pre className="fc-panel-muted fc-mono m-0 overflow-x-auto p-2 text-[11px] leading-relaxed text-[var(--fc-text-secondary)]">
              {finding.evidence_trace}
            </pre>
          ) : null}

          {disposition !== "active" &&
          (finding.original_severity || finding.disposition_reason) ? (
            <div className="fc-panel-muted space-y-1 p-2 text-[11px]">
              {finding.original_severity ? (
                <div>
                  <span className="font-medium text-[var(--fc-text-muted)]">
                    Original severity:{" "}
                  </span>
                  <span className="fc-mono uppercase">
                    {finding.original_severity}
                  </span>
                </div>
              ) : null}
              {finding.disposition_reason ? (
                <div>
                  <span className="font-medium text-[var(--fc-text-muted)]">
                    Disposition reason:{" "}
                  </span>
                  <span className="text-[var(--fc-text-secondary)]">
                    {finding.disposition_reason}
                  </span>
                </div>
              ) : null}
            </div>
          ) : null}

          {finding.origin_finding_id ? (
            <div className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
              origin_finding_id: {finding.origin_finding_id}
            </div>
          ) : null}
        </div>
      )}
    </div>
  );
}

export function RunsView({
  runs,
  selectedRunId,
  selectedRunProjectId = null,
  showProjectBadge = false,
  defaultMaxAutofixRounds = null,
  runEventRevisions,
  resetRevision = 0,
  onSelectRun,
  onSelectSpec,
}: RunsViewProps) {
  const [searchQuery, setSearchQuery] = useState("");
  const [phaseFilter, setPhaseFilter] = useState<RunPhaseFilter>("all");
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("timeline");
  const [unresolvedOnly, setUnresolvedOnly] = useState(false);
  const [rawDetail, setRawDetail] = useState<RunDetail | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [retryNonce, setRetryNonce] = useState(0);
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

  const matchedRun = selectedRunId
    ? runs.find(
        (r) =>
          r.id === selectedRunId &&
          (selectedRunProjectId != null
            ? (r.project_id ?? null) === selectedRunProjectId
            : true),
      )
    : null;

  const activeRun =
    matchedRun ??
    (selectedRunId ? null : (filteredRuns[0] ?? runs[0] ?? null));

  const activeId =
    activeRun?.id ?? (runs.length > 0 ? selectedRunId : null) ?? null;
  const activeProject = activeRun?.project_id ?? selectedRunProjectId ?? null;
  const activeKey = activeId ? runScopeKey(activeProject, activeId) : null;

  const activeRunEventRev = activeKey
    ? (runEventRevisions?.[activeKey] ?? 0)
    : 0;

  const activeRunSnapshotRev = activeRun
    ? [
        activeRun.phase,
        activeRun.updated_at ?? "",
        activeRun.finished_at ?? "",
        activeRun.autofix_round ?? 0,
        activeRun.max_autofix_rounds ?? "",
        activeRun.head_sha ?? "",
        activeRun.pr_number ?? "",
        activeRun.pr_approved ? "1" : "0",
        activeRun.coding_ms ?? 0,
        activeRun.review_ms ?? 0,
        activeRun.autofix_ms ?? 0,
        activeRun.verify_ms ?? 0,
        activeRun.needs_human_gate ?? "",
        activeRun.status_reason ?? "",
        activeRun.pause_revision ?? 0,
        activeRun.boundary_approval?.head_sha ?? "",
        activeRun.boundary_approval?.approved_at ?? "",
        activeRun.boundary_check?.passed ? "1" : "0",
        activeRun.boundary_check?.audited_by_review ? "1" : "0",
      ].join("|")
    : "";

  const detailRevision = `${activeRunSnapshotRev}#ev:${activeRunEventRev}#rst:${resetRevision}#try:${retryNonce}`;

  const detail =
    rawDetail &&
    rawDetail.id === activeId &&
    (activeProject == null || (rawDetail.project_id ?? null) === activeProject)
      ? rawDetail
      : null;

  useEffect(() => {
    if (!activeId) {
      setRawDetail(null);
      setDetailError(null);
      return;
    }
    let cancelled = false;
    setDetailError(null);
    void apiClient
      .getRun(activeId, activeProject || undefined)
      .then((data) => {
        if (!cancelled) {
          setRawDetail(data);
          setDetailError(null);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setDetailError(
            err instanceof Error ? err.message : "Failed to load run details",
          );
        }
      });
    return () => {
      cancelled = true;
    };
  }, [activeId, activeProject, detailRevision]);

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

  const rowScopePrefix = `${activeProject ?? "default"}:${activeId ?? "none"}`;

  const isRoundExpanded = (round: RoundGroup): boolean => {
    const key = `${rowScopePrefix}:${round.roundNum}`;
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
    const key = `${rowScopePrefix}:${round.roundNum}`;
    const current = isRoundExpanded(round);
    setRoundOverrides((prev) => ({ ...prev, [key]: !current }));
  };

  const toggleStep = (stepId: string) => {
    const key = `${rowScopePrefix}:${stepId}`;
    setExpandedSteps((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const toggleFinding = (findingId: string) => {
    const key = `${rowScopePrefix}:${findingId}`;
    setExpandedFindings((prev) => ({
      ...prev,
      [key]: !prev[key],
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
  const waterfallTotalMs =
    waterfallSegments.reduce((sum, seg) => sum + seg.durationMs, 0) ||
    totalMonitorMs;
  const changedFiles = detail?.changed_files ?? [];
  const totalFindingsCount = detail?.findings?.length ?? 0;
  const isStaleBoundaryGate = Boolean(
    detail &&
      detail.phase !== "needs_human" &&
      detail.needs_human_gate === "path_boundary_violation",
  );
  const showDetailGateBadge = Boolean(
    detail?.needs_human_gate && !isStaleBoundaryGate,
  );
  const showDetailSuggestedCli = Boolean(
    detail?.suggested_cli &&
      !(
        detail.phase !== "needs_human" &&
        detail.suggested_cli.includes("approve-boundary")
      ),
  );
  const isResearchRunDetail = Boolean(
    detail &&
      (detail.phase === "researching" ||
        detail.phase === "research_closed" ||
        detail.needs_human_gate === "research_decision_required" ||
        detail.branch_name.startsWith("fc/research-")),
  );

  const renderInlineFindings = (
    roundFindings: ReviewFinding[],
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
            {visible.map((finding) => {
              const fKey = `${rowScopePrefix}:${finding.id}`;
              return renderFindingRow(
                finding,
                Boolean(expandedFindings[fKey]),
                () => toggleFinding(finding.id),
              );
            })}
          </div>
        )}
      </div>
    );
  };

  return (
    <div className="grid gap-4 lg:grid-cols-[320px_1fr]">
      {/* Left Filterable, Bounded-Scroll Run Sidebar */}
      <aside className="fc-panel flex flex-col overflow-hidden self-start lg:max-h-[calc(100vh-110px)]">
        <header className="fc-hairline-b space-y-2.5 px-3.5 py-2.5">
          <div className="flex items-center justify-between">
            <span className="text-xs font-semibold">Execution Runs</span>
            <span className="fc-pill fc-pill-neutral fc-mono">
              {filteredRuns.length === runs.length
                ? runs.length
                : `${filteredRuns.length}/${runs.length}`}
            </span>
          </div>

          <label className="fc-panel-muted flex items-center gap-1.5 px-2.5 py-1.5 text-xs">
            <Search className="h-3.5 w-3.5 shrink-0 text-[var(--fc-text-muted)]" />
            <input
              type="search"
              aria-label="Search runs"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Search id, spec, branch, #PR..."
              className="w-full border-0 bg-transparent text-xs text-[var(--fc-text)] outline-none placeholder:text-[var(--fc-text-muted)]"
            />
          </label>

          <div
            className="flex flex-wrap items-center gap-1"
            role="group"
            aria-label="Filter runs by phase"
          >
            {PHASE_FILTERS.map((opt) => (
              <button
                key={opt.key}
                type="button"
                aria-pressed={phaseFilter === opt.key}
                onClick={() => setPhaseFilter(opt.key)}
                className={`cursor-pointer rounded-full border px-2 py-0.5 text-[10.5px] font-medium transition-colors ${
                  phaseFilter === opt.key
                    ? "border-[var(--fc-accent-border)] bg-[var(--fc-accent-bg)] text-[var(--fc-accent)]"
                    : "border-[var(--fc-border)] bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </header>

        <div className="max-h-[520px] divide-y divide-[var(--fc-border)] overflow-y-auto lg:max-h-[calc(100vh-250px)]">
          {filteredRuns.length === 0 ? (
            <div className="space-y-2 p-5 text-center text-xs text-[var(--fc-text-muted)]">
              <div>No runs match the current search or phase filter.</div>
              <button
                type="button"
                onClick={() => {
                  setSearchQuery("");
                  setPhaseFilter("all");
                }}
                className="fc-btn !px-2.5 !py-1 !text-[11px]"
              >
                Reset
              </button>
            </div>
          ) : (
            filteredRuns.map((run) => {
              const isSelected =
                run.id === activeId &&
                (run.project_id ?? null) === (activeProject ?? null);
              const cMs = run.coding_ms ?? 0;
              const rMs = run.review_ms ?? 0;
              const aMs = run.autofix_ms ?? 0;
              const vMs = run.verify_ms ?? 0;
              const stageSum = cMs + rMs + aMs + vMs;
              const denom = Math.max(stageSum, 1);
              const displayMs = computeRunDisplayDurationMs(run, nowMs);
              const live = isLiveRun(run);
              const relStart = formatRelativeTime(run.started_at, nowMs);

              return (
                <button
                  key={runScopeKey(run.project_id, run.id)}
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
                      <span className="fc-mono text-xs font-semibold">
                        {run.id}
                      </span>
                    </div>
                    <StatusBadge value={run.phase} />
                  </div>
                  <div className="flex items-center justify-between text-[11px] text-[var(--fc-text-secondary)]">
                    <span className="fc-mono font-medium">
                      {run.spec_id}
                      {run.pr_number ? ` · #${run.pr_number}` : ""}
                    </span>
                    <span className="fc-mono">
                      {formatRoundsRatio(
                        run.autofix_round,
                        run.max_autofix_rounds,
                        defaultMaxAutofixRounds,
                      )}
                    </span>
                  </div>
                  {(run.stage && run.stage !== "full") || run.executor_host ? (
                    <div className="flex flex-wrap items-center gap-1">
                      <RunStageBadge run={run} />
                    </div>
                  ) : null}
                  <div className="flex items-center justify-between gap-2 text-[11px] text-[var(--fc-text-muted)]">
                    <span className="fc-mono truncate">{run.target_branch}</span>
                    <div className="flex shrink-0 items-center gap-2 fc-mono">
                      {relStart ? <span>{relStart}</span> : null}
                      <span className="inline-flex items-center gap-1 text-[var(--fc-text-secondary)]">
                        {live ? (
                          <span className="fc-live-dot inline-block h-1.5 w-1.5 rounded-full bg-[var(--fc-blue)]" />
                        ) : null}
                        {formatDurationMs(displayMs)}
                      </span>
                    </div>
                  </div>
                  {stageSum > 0 && (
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
            })
          )}
        </div>
      </aside>

      {/* Right Live Execution Monitor & Round Convergence Inspector */}
      <section className="min-w-0 space-y-4">
        {detail ? (
          <>
            {detailError ? (
              <div
                role="alert"
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--fc-rose-border)] bg-[var(--fc-rose-bg)] px-3.5 py-2 text-xs text-[var(--fc-rose)]"
              >
                <span className="inline-flex items-center gap-1.5">
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                  <span>Failed to refresh run details: {detailError}</span>
                </span>
                <button
                  type="button"
                  onClick={() => setRetryNonce((n) => n + 1)}
                  className="fc-btn !px-2 !py-0.5 !text-[11px]"
                >
                  <RefreshCw className="h-3 w-3" />
                  <span>Retry</span>
                </button>
              </div>
            ) : null}

            {/* Live Execution Monitor Header */}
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
                    <RunStageBadge run={detail} />
                    {showDetailGateBadge && detail.needs_human_gate ? (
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
                      <AdeContextBadges
                        provider={detail.ade_provider}
                        workspaceRef={detail.ade_workspace_ref}
                        sessionRef={detail.coding_session_ref}
                        compact
                      />
                    </div>
                  )}
                </div>

                {/* Live Elapsed / Total Duration Readout */}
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
                    {formatRoundsRatio(
                      detail.autofix_round,
                      detail.max_autofix_rounds,
                      defaultMaxAutofixRounds,
                    )}
                  </span>
                </div>
              </div>

              {/* Horizontal Stage Latency Waterfall */}
              <div
                data-testid="stage-latency-waterfall"
                className="space-y-1.5 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
                  <span className="font-medium text-[var(--fc-text-secondary)]">
                    Stage Latency Waterfall
                  </span>
                  <span className="fc-mono font-medium text-[var(--fc-text)]">
                    {formatDurationMs(waterfallTotalMs)}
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
                          width: `${seg.percent}%`,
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

              <BoundaryIntegrityTelemetry run={detail} />

              {detail.status_reason && (
                <div className="text-xs text-[var(--fc-text-secondary)]">
                  {detail.status_reason}
                </div>
              )}

              {showDetailSuggestedCli && detail.suggested_cli && (
                <CopyCommand command={detail.suggested_cli} />
              )}
            </div>

            {/* Attempt-Bound Read-Only Research Lifecycle Panel (scoped to exact run_id) */}
            {isResearchRunDetail ? (
              <ResearchSignalsPanel
                key={`${detail.project_id ?? activeProject ?? "default"}:${detail.spec_id}:${detail.id}`}
                specId={detail.spec_id}
                projectId={detail.project_id ?? activeProject}
                runId={detail.id}
                researchEventRevision={activeRunEventRev}
                resetRevision={resetRevision}
              />
            ) : null}

            {/* Inspector Sub-Tabs: Round Timeline | Changed Files (N) */}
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
                <div className="p-4" data-testid="changed-files-panel">
                  {changedFiles.length === 0 ? (
                    <div className="py-6 text-center text-xs text-[var(--fc-text-muted)]">
                      No changed files recorded for this run yet.
                    </div>
                  ) : (
                    <ul className="m-0 list-none divide-y divide-[var(--fc-border)] rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-0">
                      {changedFiles.map((filePath) => (
                        <li
                          key={filePath}
                          className="flex items-center gap-2 px-3 py-2 text-xs"
                        >
                          <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[var(--fc-accent)]" />
                          <code className="fc-mono break-all text-[var(--fc-text)]">
                            {filePath}
                          </code>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              ) : (
                <div className="space-y-3 p-4">
                  {roundGroups.length === 0 ? (
                    <div className="py-6 text-center text-xs text-[var(--fc-text-muted)]">
                      No timeline steps recorded yet.
                    </div>
                  ) : (
                    roundGroups.map((round) => {
                      const open = isRoundExpanded(round);
                      const lastReviewIdx = round.primarySteps.reduce(
                        (acc, step, idx) =>
                          step.kind === "review" ? idx : acc,
                        -1,
                      );

                      return (
                        <section
                          key={round.roundNum}
                          data-round-card={round.roundNum}
                          className="overflow-hidden rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)]"
                        >
                          <button
                            type="button"
                            onClick={() => toggleRound(round)}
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
                              {/* Compact Micro-Step Verification Strip (path_check, pr_sync) */}
                              {round.microSteps.length > 0 && (
                                <div
                                  data-testid={`round-${round.roundNum}-micro-strip`}
                                  className="space-y-1.5 rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-3 py-1.5"
                                >
                                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px]">
                                    {round.microSteps.map((micro) => {
                                      const microKey = `${rowScopePrefix}:${micro.id}`;
                                      const microHasDetails = Boolean(
                                        micro.output_excerpt ||
                                          micro.diff_excerpt,
                                      );
                                      const microOpen = Boolean(
                                        expandedSteps[microKey],
                                      );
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
                                              effectiveStepDurationMs(
                                                micro,
                                                nowMs,
                                              ),
                                            )}
                                          </span>
                                          {microHasDetails && (
                                            <button
                                              type="button"
                                              onClick={() =>
                                                toggleStep(micro.id)
                                              }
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
                                    const microKey = `${rowScopePrefix}:${micro.id}`;
                                    if (!expandedSteps[microKey]) return null;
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
                                            {renderHighlightedDiff(
                                              micro.diff_excerpt,
                                            )}
                                          </pre>
                                        ) : null}
                                      </div>
                                    );
                                  })}
                                </div>
                              )}

                              {/* Primary Execution Steps (preserving chronological order) */}
                              <div className="space-y-2">
                                {round.primarySteps.map((step, idx) => {
                                  const stepKey = `${rowScopePrefix}:${step.id}`;
                                  const hasDetails = Boolean(
                                    step.output_excerpt || step.diff_excerpt,
                                  );
                                  const isExpanded = Boolean(
                                    expandedSteps[stepKey],
                                  );
                                  const isReview = step.kind === "review";
                                  const isCodingOrFix =
                                    step.kind === "coding" ||
                                    step.kind === "autofix";
                                  const injected = step.lessons_injected ?? [];
                                  const stepDurationMs =
                                    effectiveStepDurationMs(step, nowMs);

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
                                          <span className="text-xs font-medium">
                                            {step.summary}
                                          </span>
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
                                          {isCodingOrFix &&
                                            injected.length > 0 && (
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
                                              onClick={() =>
                                                toggleStep(step.id)
                                              }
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
                                              {renderHighlightedDiff(
                                                step.diff_excerpt,
                                              )}
                                            </pre>
                                          ) : null}
                                        </div>
                                      )}

                                      {/* Bind Round Findings Inline Directly Beneath Review Step */}
                                      {idx === lastReviewIdx &&
                                        renderInlineFindings(
                                          round.findings,
                                          round.roundNum,
                                        )}
                                    </div>
                                  );
                                })}

                                {/* Fallback: Findings exist in a round with no review step */}
                                {lastReviewIdx === -1 &&
                                  renderInlineFindings(
                                    round.findings,
                                    round.roundNum,
                                  )}
                              </div>
                            </div>
                          )}
                        </section>
                      );
                    })
                  )}
                </div>
              )}
            </div>
          </>
        ) : detailError ? (
          <div
            role="alert"
            className="fc-panel flex flex-col items-center gap-3 p-8 text-center text-xs"
          >
            <AlertTriangle className="h-5 w-5 text-[var(--fc-rose)]" />
            <div className="space-y-1">
              <div className="font-semibold text-[var(--fc-text)]">
                Unable to load run details
              </div>
              <div className="text-[var(--fc-text-secondary)]">
                {detailError}
              </div>
            </div>
            <button
              type="button"
              onClick={() => setRetryNonce((n) => n + 1)}
              className="fc-btn !px-3 !py-1.5"
            >
              <RefreshCw className="h-3.5 w-3.5" />
              <span>Retry</span>
            </button>
          </div>
        ) : (
          <div className="fc-panel p-8 text-center text-xs text-[var(--fc-text-muted)]">
            Loading run details...
          </div>
        )}
      </section>
    </div>
  );
}
