import { Laptop, Search, Server } from "lucide-react";
import type { RunRecord } from "../api/client";
import {
  computeElapsedMs,
  formatDurationMs,
  formatRelativeTime,
} from "../utils/format";
import { isLiveRun } from "../utils/specPartitions";
import { StatusBadge } from "./StatusBadge";

export type RunPhaseFilter = "all" | "live" | "needs_human" | "merged" | "aborted";

const PHASE_FILTERS: Array<{ key: RunPhaseFilter; label: string }> = [
  { key: "all", label: "All" },
  { key: "live", label: "Live" },
  { key: "needs_human", label: "Needs You" },
  { key: "merged", label: "Merged" },
  { key: "aborted", label: "Aborted" },
];

export function renderRunStageBadge(run: RunRecord) {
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

export function computeRunDisplayDurationMs(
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

interface RunSidebarProps {
  totalCount: number;
  filteredRuns: RunRecord[];
  activeId: string | null;
  activeProject: string | null;
  showProjectBadge: boolean;
  searchQuery: string;
  phaseFilter: RunPhaseFilter;
  nowMs: number;
  onSearchChange: (value: string) => void;
  onPhaseFilterChange: (value: RunPhaseFilter) => void;
  onResetFilters: () => void;
  onSelectRun: (runId: string, projectId?: string | null) => void;
}

export function RunSidebar({
  totalCount,
  filteredRuns,
  activeId,
  activeProject,
  showProjectBadge,
  searchQuery,
  phaseFilter,
  nowMs,
  onSearchChange,
  onPhaseFilterChange,
  onResetFilters,
  onSelectRun,
}: RunSidebarProps) {
  return (
    <aside className="fc-panel flex flex-col overflow-hidden self-start lg:max-h-[calc(100vh-110px)]">
      <header className="fc-hairline-b space-y-2.5 px-3.5 py-2.5">
        <div className="flex items-center justify-between">
          <span className="text-xs font-semibold">Execution Runs</span>
          <span className="fc-pill fc-pill-neutral fc-mono">
            {filteredRuns.length === totalCount
              ? totalCount
              : `${filteredRuns.length}/${totalCount}`}
          </span>
        </div>

        <label className="fc-panel-muted flex items-center gap-1.5 px-2.5 py-1.5 text-xs">
          <Search className="h-3.5 w-3.5 shrink-0 text-[var(--fc-text-muted)]" />
          <input
            type="search"
            aria-label="Search runs"
            value={searchQuery}
            onChange={(e) => onSearchChange(e.target.value)}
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
              onClick={() => onPhaseFilterChange(opt.key)}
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
              onClick={onResetFilters}
              className="fc-btn !px-2.5 !py-1 !text-[11px]"
            >
              Reset
            </button>
          </div>
        ) : (
          filteredRuns.map((run) => {
            const isSelected =
              run.id === activeId &&
              (!activeProject || run.project_id === activeProject);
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
                    rounds {run.autofix_round ?? 0}/
                    {run.max_autofix_rounds ?? 2}
                  </span>
                </div>
                {(run.stage && run.stage !== "full") || run.executor_host ? (
                  <div className="flex flex-wrap items-center gap-1">
                    {renderRunStageBadge(run)}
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
  );
}
