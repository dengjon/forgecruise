import {
  AlertTriangle,
  Archive,
  FileEdit,
  FolderGit2,
  GitBranch,
  GitMerge,
  Layers,
  Network,
  Play,
  RotateCcw,
  Search,
  ShieldCheck,
  Table2,
  User,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import type { RunRecord, SpecView } from "../api/client";
import {
  BoundaryPausePanel,
  SpecControlBadges,
  SpecHoldCallout,
  formatSuggestedBoundaryCli,
} from "../components/BoundarySignals";
import { CopyCommand } from "../components/CopyCommand";
import { ResearchSummaryCard } from "../components/ResearchSignals";
import { SpecTable } from "../components/SpecTable";
import { StacksDagView } from "../components/StacksDagView";
import { AdeContextBadges, SpecStageBadge } from "../components/StageBadges";
import { StatusBadge } from "../components/StatusBadge";
import { formatElapsed } from "../utils/format";
import {
  isActivePipelineSpec,
  isArchiveSpec,
  isBlockedReady,
  isDraftSpec,
  isLiveRun,
  isLiveSpec,
  isNeedsYouSpec,
  isPendingPromotion,
  isRunnableReady,
  matchesFunnelFilter,
  specKey,
  type PipelineFunnelKey,
  type SpecGroupBy,
} from "../utils/specPartitions";
import type { SpecPartition, SpecsViewMode } from "../utils/urlState";

export interface SpecsViewProps {
  specs: SpecView[];
  runs: RunRecord[];
  defaultBranch?: string;
  defaultMaxAutofixRounds?: number | null;
  partition: SpecPartition;
  viewMode: SpecsViewMode;
  statusFilter: string;
  branchFilter: string;
  kindFilter: string;
  ownerFilter: string;
  ownerOptions: string[];
  searchQuery: string;
  showProjectBadge?: boolean;
  onPartitionChange: (next: SpecPartition) => void;
  onViewModeChange: (next: SpecsViewMode) => void;
  onStatusFilterChange: (next: string) => void;
  onBranchFilterChange: (next: string) => void;
  onKindFilterChange: (next: string) => void;
  onOwnerFilterChange: (next: string) => void;
  onSearchQueryChange: (next: string) => void;
  onSelectSpec: (specId: string, projectId?: string | null) => void;
  onOpenRun: (runId: string, projectId?: string | null) => void;
}

const KIND_OPTIONS = ["all", "feat", "fix", "refactor", "perf", "spike", "promote"] as const;

export function SpecsView({
  specs,
  runs,
  defaultBranch = "main",
  defaultMaxAutofixRounds = null,
  partition,
  viewMode,
  statusFilter,
  branchFilter,
  kindFilter,
  ownerFilter,
  ownerOptions,
  searchQuery,
  showProjectBadge = false,
  onPartitionChange,
  onViewModeChange,
  onStatusFilterChange,
  onBranchFilterChange,
  onKindFilterChange,
  onOwnerFilterChange,
  onSearchQueryChange,
  onSelectSpec,
  onOpenRun,
}: SpecsViewProps) {
  const [groupBy, setGroupBy] = useState<SpecGroupBy>("status");
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  const activePipelineSpecs = useMemo(
    () => specs.filter(isActivePipelineSpec),
    [specs],
  );
  const draftPoolSpecs = useMemo(() => specs.filter(isDraftSpec), [specs]);
  const archiveSpecs = useMemo(() => specs.filter(isArchiveSpec), [specs]);

  const needsYouSpecs = useMemo(
    () => specs.filter(isNeedsYouSpec),
    [specs],
  );

  const standaloneControlledSpecs = useMemo(
    () =>
      specs.filter(
        (spec) =>
          !isNeedsYouSpec(spec) &&
          !isArchiveSpec(spec) &&
          !spec.archived &&
          spec.status !== "merged" &&
          spec.status !== "closed" &&
          (Boolean(spec.held) || Boolean(spec.forced_verify_profile?.trim())),
      ),
    [specs],
  );

  const liveRuns = useMemo(() => {
    const matched = runs.filter(isLiveRun);
    const seen = new Set(matched.map((r) => `${r.project_id ?? "default"}:${r.id}`));
    const extra: RunRecord[] = [];
    for (const spec of activePipelineSpecs) {
      if (
        isLiveSpec(spec) &&
        spec.latest_run_id &&
        spec.latest_run_phase &&
        !seen.has(`${spec.project_id ?? "default"}:${spec.latest_run_id}`)
      ) {
        extra.push({
          id: spec.latest_run_id,
          project_id: spec.project_id,
          spec_id: spec.id,
          phase: spec.latest_run_phase,
          branch_name: "",
          target_branch: spec.target_branch,
          autofix_round: spec.autofix_round ?? 0,
          max_autofix_rounds: defaultMaxAutofixRounds ?? 0,
          pr_approved: false,
          pr_number: spec.pr_number,
          pr_url: spec.pr_url,
          coding_ms: 0,
          review_ms: 0,
          autofix_ms: 0,
          verify_ms: 0,
          stage: "full",
          status_reason: "",
          started_at: spec.latest_run_started_at ?? undefined,
        });
      }
    }
    return [...matched, ...extra];
  }, [runs, activePipelineSpecs, defaultMaxAutofixRounds]);

  useEffect(() => {
    if (liveRuns.length === 0) return;
    setNowMs(Date.now());
    const timer = window.setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => window.clearInterval(timer);
  }, [liveRuns.length]);

  const funnelCounts = useMemo(() => {
    let needsYou = 0;
    let active = 0;
    let runnable = 0;
    let blocked = 0;
    let pendingPromotion = 0;

    for (const spec of activePipelineSpecs) {
      if (isNeedsYouSpec(spec)) needsYou += 1;
      if (isLiveSpec(spec)) active += 1;
      if (isRunnableReady(spec)) runnable += 1;
      if (isBlockedReady(spec)) blocked += 1;
      if (isPendingPromotion(spec)) pendingPromotion += 1;
    }

    return { needsYou, active, runnable, blocked, pendingPromotion };
  }, [activePipelineSpecs]);

  const availableBranches = useMemo(() => {
    const branches = new Set<string>();
    for (const spec of specs) {
      if (spec.target_branch) branches.add(spec.target_branch);
      if (spec.promote_from) branches.add(spec.promote_from);
    }
    if (branchFilter.trim()) {
      branches.add(branchFilter.trim());
    }
    return Array.from(branches).sort((a, b) => a.localeCompare(b));
  }, [specs, branchFilter]);

  const availableOwners = useMemo(() => {
    const byLower = new Map<string, string>();
    for (const owner of ownerOptions) {
      const trimmed = owner.trim();
      if (trimmed && !byLower.has(trimmed.toLowerCase())) {
        byLower.set(trimmed.toLowerCase(), trimmed);
      }
    }
    for (const spec of specs) {
      const trimmed = spec.owner?.trim() ?? "";
      if (trimmed && !byLower.has(trimmed.toLowerCase())) {
        byLower.set(trimmed.toLowerCase(), trimmed);
      }
    }
    const trimmedFilter = ownerFilter.trim();
    if (trimmedFilter && !byLower.has(trimmedFilter.toLowerCase())) {
      byLower.set(trimmedFilter.toLowerCase(), trimmedFilter);
    }
    return Array.from(byLower.values()).sort((a, b) => a.localeCompare(b));
  }, [ownerOptions, specs, ownerFilter]);

  const partitionSpecs = useMemo(() => {
    if (partition === "draft") return draftPoolSpecs;
    if (partition === "archive") return archiveSpecs;
    return activePipelineSpecs;
  }, [partition, activePipelineSpecs, draftPoolSpecs, archiveSpecs]);

  const effectiveKind = kindFilter || "all";
  const effectiveBranch = branchFilter || "all";
  const effectiveOwner = useMemo(() => {
    const trimmed = ownerFilter.trim();
    if (!trimmed) return "all";
    const matched = availableOwners.find(
      (owner) => owner.toLowerCase() === trimmed.toLowerCase(),
    );
    return matched ?? trimmed;
  }, [ownerFilter, availableOwners]);

  const filteredSpecs = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return partitionSpecs.filter((spec) => {
      if (partition === "active" && statusFilter && !matchesFunnelFilter(spec, statusFilter)) {
        return false;
      }
      if (effectiveKind === "promote") {
        if (!spec.promote_from) return false;
      } else if (effectiveKind !== "all" && spec.kind !== effectiveKind) {
        return false;
      }
      if (
        effectiveBranch !== "all" &&
        spec.target_branch !== effectiveBranch &&
        spec.promote_from !== effectiveBranch
      ) {
        return false;
      }
      if (
        effectiveOwner !== "all" &&
        (spec.owner?.trim().toLowerCase() ?? "") !==
          effectiveOwner.toLowerCase()
      ) {
        return false;
      }
      if (!q) return true;
      const prText = spec.pr_number != null ? `#${spec.pr_number}` : "";
      const allowedPathsText = (spec.allowed_paths ?? []).join(" ").toLowerCase();
      const boundaryPathsText = (spec.boundary_pause?.offending_paths ?? [])
        .join(" ")
        .toLowerCase();
      const boundaryReasonsText = (spec.boundary_pause?.nonwaivable_reasons ?? [])
        .join(" ")
        .toLowerCase();
      return (
        spec.id.toLowerCase().includes(q) ||
        spec.title.toLowerCase().includes(q) ||
        spec.target_branch.toLowerCase().includes(q) ||
        (spec.promote_from?.toLowerCase().includes(q) ?? false) ||
        (spec.project_id?.toLowerCase().includes(q) ?? false) ||
        (spec.owner?.toLowerCase().includes(q) ?? false) ||
        (spec.executor_host?.toLowerCase().includes(q) ?? false) ||
        (spec.boundary_pause?.executor_host?.toLowerCase().includes(q) ?? false) ||
        (spec.boundary_pause?.pause_digest?.toLowerCase().includes(q) ?? false) ||
        (spec.gate_reason?.toLowerCase().includes(q) ?? false) ||
        (spec.hold_reason?.toLowerCase().includes(q) ?? false) ||
        (spec.held_by?.toLowerCase().includes(q) ?? false) ||
        (spec.forced_verify_profile?.toLowerCase().includes(q) ?? false) ||
        (spec.research_summary?.attempt_id?.toLowerCase().includes(q) ?? false) ||
        (spec.research_summary?.backend?.toLowerCase().includes(q) ?? false) ||
        (spec.research_summary?.finding?.toLowerCase().includes(q) ?? false) ||
        (Boolean(spec.held) && "held".includes(q)) ||
        allowedPathsText.includes(q) ||
        boundaryPathsText.includes(q) ||
        boundaryReasonsText.includes(q) ||
        prText.includes(q) ||
        (spec.pr_number != null && String(spec.pr_number).includes(q))
      );
    });
  }, [
    partitionSpecs,
    partition,
    statusFilter,
    effectiveKind,
    effectiveBranch,
    effectiveOwner,
    searchQuery,
  ]);

  const hasActiveFilters = Boolean(
    statusFilter ||
      effectiveBranch !== "all" ||
      effectiveKind !== "all" ||
      effectiveOwner !== "all" ||
      searchQuery.trim(),
  );

  const handleResetFilters = () => {
    onStatusFilterChange("");
    onBranchFilterChange("");
    onKindFilterChange("");
    onOwnerFilterChange("");
    onSearchQueryChange("");
  };

  const handleFunnelClick = (key: PipelineFunnelKey) => {
    if (partition !== "active") {
      onPartitionChange("active");
    }
    onStatusFilterChange(statusFilter === key ? "" : key);
  };

  const funnelItems: Array<{
    key: PipelineFunnelKey;
    label: string;
    count: number;
    toneClass: string;
  }> = [
    {
      key: "needs_you",
      label: "Needs You",
      count: funnelCounts.needsYou,
      toneClass: "fc-pill-amber",
    },
    {
      key: "active",
      label: "Active",
      count: funnelCounts.active,
      toneClass: "fc-pill-blue",
    },
    {
      key: "runnable",
      label: "Runnable",
      count: funnelCounts.runnable,
      toneClass: "fc-pill-emerald",
    },
    {
      key: "blocked",
      label: "Blocked",
      count: funnelCounts.blocked,
      toneClass: "fc-pill-neutral",
    },
  ];

  if (funnelCounts.pendingPromotion > 0) {
    funnelItems.push({
      key: "pending_promotion",
      label: "Pending Promotion",
      count: funnelCounts.pendingPromotion,
      toneClass: "fc-pill-amber",
    });
  }

  const effectiveViewMode: SpecsViewMode =
    partition === "active" ? viewMode : "table";

  return (
    <div className="space-y-4">
      {/* Top Live Ops Strip */}
      <section
        aria-label="Live Ops Strip"
        className="fc-panel flex flex-wrap items-center justify-between gap-3 px-3.5 py-2.5"
      >
        <div
          className="flex flex-wrap items-center gap-1.5"
          role="group"
          aria-label="Pipeline funnel counters"
        >
          {funnelItems.map((item) => {
            const isSelected = partition === "active" && statusFilter === item.key;
            return (
              <button
                key={item.key}
                type="button"
                aria-pressed={isSelected}
                onClick={() => handleFunnelClick(item.key)}
                className={`flex cursor-pointer items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs font-medium transition-all ${
                  isSelected
                    ? "border-[var(--fc-accent)] bg-[var(--fc-accent-bg)] text-[var(--fc-accent)]"
                    : "border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] text-[var(--fc-text-secondary)] hover:border-[var(--fc-border-strong)] hover:text-[var(--fc-text)]"
                }`}
              >
                <span>{item.label}</span>
                <span className={`fc-pill fc-mono !px-1.5 !py-0 ${item.toneClass}`}>
                  {item.count}
                </span>
              </button>
            );
          })}
        </div>

        {/* Live Active-Run Shortcut Pills */}
        {liveRuns.length > 0 && (
          <div
            className="flex flex-wrap items-center gap-1.5"
            aria-label="Live active runs"
          >
            {liveRuns.map((run) => {
              const elapsed = formatElapsed(run.started_at, nowMs);
              const phaseLabel = run.phase.replaceAll("_", " ");
              const parts = [
                run.spec_id,
                `${phaseLabel} r${run.autofix_round ?? 0}`,
              ];
              if (elapsed) parts.push(elapsed);
              if (run.pr_number) parts.push(`PR #${run.pr_number}`);

              return (
                <button
                  key={`${run.project_id ?? "default"}:${run.id}`}
                  type="button"
                  onClick={() => onOpenRun(run.id, run.project_id)}
                  className="fc-pill fc-pill-blue fc-mono cursor-pointer transition-opacity hover:opacity-85"
                  title={`Jump to live run ${run.id}`}
                >
                  <span className="fc-live-dot inline-block h-1.5 w-1.5 rounded-full bg-[var(--fc-blue)]" />
                  <Play className="h-2.5 w-2.5" />
                  <span>{parts.join(" · ")}</span>
                </button>
              );
            })}
          </div>
        )}
      </section>

      {/* High-Contrast Needs You Callout Panel (zero height when empty) */}
      {needsYouSpecs.length > 0 && (
        <section
          aria-label="Needs You gates"
          className="fc-panel overflow-hidden border-[var(--fc-amber-border)]"
        >
          <div className="fc-hairline-b flex flex-wrap items-center justify-between gap-2 bg-[var(--fc-amber-bg)] px-4 py-2.5">
            <div className="flex items-center gap-2">
              <AlertTriangle className="h-4 w-4 text-[var(--fc-amber)]" />
              <h2 className="m-0 text-sm font-semibold">
                Needs You ({needsYouSpecs.length})
              </h2>
              <span className="text-xs text-[var(--fc-text-secondary)]">
                High-leverage gates awaiting explicit CLI or PR action
              </span>
            </div>
            <span className="fc-pill fc-pill-amber fc-mono">
              Single Mutation Surface
            </span>
          </div>

          <div className="grid gap-3 bg-[var(--fc-surface-recessed)] p-3.5 md:grid-cols-2">
            {needsYouSpecs.map((item) => {
              const isDanger =
                item.active_gate === "path_boundary_violation" ||
                item.active_gate === "circuit_breaker_tripped";
              const errorExcerpt =
                item.dispatch_error_excerpt ??
                item.handoff?.error_excerpt ??
                null;
              const effectiveSuggestedCli = formatSuggestedBoundaryCli(
                item.suggested_cli,
                item.boundary_pause,
              );
              return (
                <div
                  key={specKey(item)}
                  className="fc-card flex flex-col justify-between gap-2.5 p-3.5"
                  style={{
                    borderLeftWidth: "3px",
                    borderLeftColor: isDanger
                      ? "var(--fc-rose)"
                      : "var(--fc-amber)",
                  }}
                >
                  <div className="space-y-1.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        {showProjectBadge && item.project_id ? (
                          <span className="fc-pill fc-pill-neutral fc-mono">
                            <FolderGit2 className="h-3 w-3 opacity-70" />
                            {item.project_id}
                          </span>
                        ) : null}
                        <button
                          type="button"
                          onClick={() => onSelectSpec(item.id, item.project_id)}
                          className="fc-mono cursor-pointer border-0 bg-transparent p-0 text-xs font-semibold text-[var(--fc-text)] underline-offset-2 hover:underline"
                        >
                          {item.id}
                        </button>
                        {item.active_gate ? (
                          <StatusBadge value={item.active_gate} variant="gate" />
                        ) : null}
                        <SpecStageBadge spec={item} />
                        <SpecControlBadges spec={item} compact />
                        {item.owner ? (
                          <span className="fc-pill fc-pill-neutral fc-mono">
                            <User className="h-3 w-3 opacity-70" />@{item.owner}
                          </span>
                        ) : null}
                      </div>
                      {item.latest_run_id ? (
                        <button
                          type="button"
                          onClick={() =>
                            onOpenRun(item.latest_run_id!, item.project_id)
                          }
                          className="fc-btn fc-mono !px-2 !py-0.5 !text-[11px]"
                        >
                          {item.latest_run_id}
                        </button>
                      ) : null}
                    </div>
                    <div className="text-xs font-medium">{item.title}</div>
                    {item.gate_reason ? (
                      <div className="text-xs text-[var(--fc-text-secondary)]">
                        {item.gate_reason}
                      </div>
                    ) : null}
                    {item.held ? (
                      <SpecHoldCallout spec={item} compact />
                    ) : null}
                    {item.boundary_pause ? (
                      <BoundaryPausePanel
                        pause={item.boundary_pause}
                        compact
                      />
                    ) : null}
                    {item.research_summary ? (
                      <ResearchSummaryCard
                        summary={item.research_summary}
                        compact
                      />
                    ) : null}
                    {errorExcerpt ? (
                      <pre className="fc-mono m-0 overflow-x-auto whitespace-pre-wrap rounded border border-[var(--fc-rose-border)] bg-[var(--fc-rose-bg)] p-2 text-[11px] text-[var(--fc-rose)]">
                        {errorExcerpt}
                      </pre>
                    ) : null}
                    {item.handoff &&
                    (item.handoff.ade_provider ||
                      item.handoff.ade_workspace_ref ||
                      item.handoff.ade_session_ref) ? (
                      <div className="flex flex-wrap items-center gap-1">
                        <AdeContextBadges
                          provider={item.handoff.ade_provider}
                          workspaceRef={item.handoff.ade_workspace_ref}
                          sessionRef={item.handoff.ade_session_ref}
                          compact
                        />
                      </div>
                    ) : null}
                  </div>

                  {effectiveSuggestedCli ? (
                    <CopyCommand command={effectiveSuggestedCli} compact />
                  ) : null}
                </div>
              );
            })}
          </div>
        </section>
      )}

      {/* Read-Only Active Spec Controls (Holds & Escalated Verify Profiles outside Needs You) */}
      {standaloneControlledSpecs.length > 0 && (
        <section
          aria-label="Active spec controls"
          data-testid="spec-controls-section"
          className="fc-panel overflow-hidden border-[var(--fc-border-strong)]"
        >
          <div className="fc-hairline-b flex flex-wrap items-center justify-between gap-2 bg-[var(--fc-surface-recessed)] px-4 py-2">
            <div className="flex items-center gap-2">
              <ShieldCheck className="h-4 w-4 text-[var(--fc-accent)]" />
              <h2 className="m-0 text-xs font-semibold uppercase tracking-wider text-[var(--fc-text)]">
                Active Spec Controls ({standaloneControlledSpecs.length})
              </h2>
            </div>
            <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
              Read-Only State
            </span>
          </div>

          <div className="grid gap-3 bg-[var(--fc-surface-recessed)] p-3 md:grid-cols-2">
            {standaloneControlledSpecs.map((item) => (
              <div
                key={specKey(item)}
                className="fc-card flex flex-col justify-between gap-2 p-3"
              >
                <div className="space-y-1.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-1.5">
                      {showProjectBadge && item.project_id ? (
                        <span className="fc-pill fc-pill-neutral fc-mono">
                          <FolderGit2 className="h-3 w-3 opacity-70" />
                          {item.project_id}
                        </span>
                      ) : null}
                      <button
                        type="button"
                        onClick={() => onSelectSpec(item.id, item.project_id)}
                        className="fc-mono cursor-pointer border-0 bg-transparent p-0 text-xs font-semibold text-[var(--fc-text)] underline-offset-2 hover:underline"
                      >
                        {item.id}
                      </button>
                      <SpecControlBadges spec={item} compact />
                    </div>
                    {item.latest_run_id ? (
                      <button
                        type="button"
                        onClick={() =>
                          onOpenRun(item.latest_run_id!, item.project_id)
                        }
                        className="fc-btn fc-mono !px-2 !py-0.5 !text-[11px]"
                      >
                        {item.latest_run_id}
                      </button>
                    ) : null}
                  </div>
                  <div className="text-xs font-medium">{item.title}</div>
                  {item.held ? (
                    <SpecHoldCallout spec={item} compact />
                  ) : null}
                </div>
              </div>
            ))}
          </div>
        </section>
      )}

      {/* Lifecycle Partitions & View Mode Switcher */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div
          role="tablist"
          aria-label="Spec lifecycle partitions"
          className="flex flex-wrap items-center gap-1 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-1"
        >
          <button
            type="button"
            role="tab"
            aria-selected={partition === "active"}
            onClick={() => onPartitionChange("active")}
            className={`flex cursor-pointer items-center gap-1.5 rounded-md border px-3 py-1 text-xs font-medium transition-all ${
              partition === "active"
                ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)] shadow-2xs"
                : "border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
            }`}
          >
            <Layers className="h-3.5 w-3.5" />
            <span>Active Pipeline</span>
            <span className="fc-mono text-[11px] opacity-75">
              {activePipelineSpecs.length}
            </span>
          </button>

          <button
            type="button"
            role="tab"
            aria-selected={partition === "draft"}
            onClick={() => onPartitionChange("draft")}
            className={`flex cursor-pointer items-center gap-1.5 rounded-md border px-3 py-1 text-xs font-medium transition-all ${
              partition === "draft"
                ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)] shadow-2xs"
                : "border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
            }`}
          >
            <FileEdit className="h-3.5 w-3.5" />
            <span>Draft Pool</span>
            <span className="fc-mono text-[11px] opacity-75">
              {draftPoolSpecs.length}
            </span>
          </button>

          <button
            type="button"
            role="tab"
            aria-selected={partition === "archive"}
            onClick={() => onPartitionChange("archive")}
            className={`flex cursor-pointer items-center gap-1.5 rounded-md border px-3 py-1 text-xs font-medium transition-all ${
              partition === "archive"
                ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)] shadow-2xs"
                : "border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
            }`}
          >
            <Archive className="h-3.5 w-3.5" />
            <span>Archive</span>
            <span className="fc-mono text-[11px] opacity-75">
              {archiveSpecs.length}
            </span>
          </button>
        </div>

        {/* Table <-> Stacks & DAG Switcher */}
        <div
          role="group"
          aria-label="Specs view mode"
          className="flex items-center gap-1 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-1"
        >
          <button
            type="button"
            aria-pressed={effectiveViewMode === "table"}
            onClick={() => onViewModeChange("table")}
            className={`flex cursor-pointer items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs font-medium transition-all ${
              effectiveViewMode === "table"
                ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)] shadow-2xs"
                : "border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
            }`}
          >
            <Table2 className="h-3.5 w-3.5" />
            <span>Table</span>
          </button>

          <button
            type="button"
            aria-pressed={effectiveViewMode === "stacks"}
            disabled={partition !== "active"}
            onClick={() => onViewModeChange("stacks")}
            title={
              partition !== "active"
                ? "Stacks & DAG is available in Active Pipeline"
                : "View integration branch stacks and dependency topology"
            }
            className={`flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs font-medium transition-all ${
              partition !== "active"
                ? "cursor-not-allowed border-transparent bg-transparent text-[var(--fc-text-muted)] opacity-50"
                : effectiveViewMode === "stacks"
                  ? "cursor-pointer border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)] shadow-2xs"
                  : "cursor-pointer border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
            }`}
          >
            <Network className="h-3.5 w-3.5" />
            <span>Stacks &amp; DAG</span>
          </button>
        </div>
      </div>

      {/* Multi-Facet Filter & Grouping Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2.5">
        <div
          className="flex flex-wrap items-center gap-1 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-1"
          role="group"
          aria-label="Filter by kind"
        >
          {KIND_OPTIONS.map((kind) => {
            const active = effectiveKind === kind;
            return (
              <button
                key={kind}
                type="button"
                onClick={() => onKindFilterChange(kind === "all" ? "" : kind)}
                className={`inline-flex cursor-pointer items-center gap-1 rounded-md border px-2.5 py-1 text-[11px] uppercase transition-all ${
                  active
                    ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] font-semibold text-[var(--fc-text)] shadow-2xs"
                    : "border-transparent bg-transparent font-medium text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                }`}
              >
                {kind === "promote" ? <GitMerge className="h-3 w-3" /> : null}
                <span>{kind}</span>
              </button>
            );
          })}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <label className="fc-panel flex items-center gap-1.5 px-2.5 py-1.5 text-xs">
            <GitBranch className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
            <select
              aria-label="Filter by branch"
              value={effectiveBranch}
              onChange={(e) =>
                onBranchFilterChange(e.target.value === "all" ? "" : e.target.value)
              }
              className="fc-mono cursor-pointer border-0 bg-transparent pr-1 text-xs text-[var(--fc-text)] outline-none"
            >
              <option value="all">All Branches</option>
              {availableBranches.map((branch) => (
                <option key={branch} value={branch}>
                  {branch}
                </option>
              ))}
            </select>
          </label>

          {availableOwners.length > 0 && (
            <label className="fc-panel flex items-center gap-1.5 px-2.5 py-1.5 text-xs">
              <User className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
              <select
                aria-label="Filter specs by owner"
                value={effectiveOwner}
                onChange={(e) =>
                  onOwnerFilterChange(
                    e.target.value === "all" ? "" : e.target.value,
                  )
                }
                className="fc-mono cursor-pointer border-0 bg-transparent pr-1 text-xs text-[var(--fc-text)] outline-none"
              >
                <option value="all">Any Owner</option>
                {availableOwners.map((owner) => (
                  <option key={owner} value={owner}>
                    @{owner}
                  </option>
                ))}
              </select>
            </label>
          )}

          {effectiveViewMode === "table" && (
            <label className="fc-panel flex items-center gap-1.5 px-2.5 py-1.5 text-xs">
              <span className="text-[11px] text-[var(--fc-text-muted)]">Group</span>
              <select
                aria-label="Group specs by"
                value={groupBy}
                onChange={(e) => setGroupBy(e.target.value as SpecGroupBy)}
                className="cursor-pointer border-0 bg-transparent pr-1 text-xs text-[var(--fc-text)] outline-none"
              >
                <option value="status">Status</option>
                <option value="branch">Branch Stack</option>
                <option value="owner">Owner</option>
                <option value="flat">Flat</option>
              </select>
            </label>
          )}

          <div className="fc-panel flex items-center gap-2 px-3 py-1.5">
            <Search className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
            <input
              type="search"
              value={searchQuery}
              onChange={(e) => onSearchQueryChange(e.target.value)}
              placeholder="Search ID, title, branch, path, PR, gate..."
              aria-label="Search specs"
              className="w-60 border-0 bg-transparent text-xs text-[var(--fc-text)] outline-none placeholder:text-[var(--fc-text-muted)]"
            />
          </div>

          {hasActiveFilters && (
            <button
              type="button"
              onClick={handleResetFilters}
              className="fc-btn !py-1.5"
            >
              <RotateCcw className="h-3.5 w-3.5 opacity-75" />
              <span>Reset</span>
            </button>
          )}
        </div>
      </div>

      {/* Primary View Body */}
      {effectiveViewMode === "stacks" ? (
        <StacksDagView
          specs={filteredSpecs}
          defaultBranch={defaultBranch}
          showProjectBadge={showProjectBadge}
          onSelectSpec={onSelectSpec}
          onOpenRun={onOpenRun}
        />
      ) : (
        <SpecTable
          specs={filteredSpecs}
          partition={partition}
          groupBy={groupBy}
          nowMs={nowMs}
          showProjectBadge={showProjectBadge}
          onSelectSpec={onSelectSpec}
          onOpenRun={onOpenRun}
        />
      )}
    </div>
  );
}
