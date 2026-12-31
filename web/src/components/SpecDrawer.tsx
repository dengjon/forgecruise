import {
  ArrowDownRight,
  ArrowUpRight,
  Clock,
  ExternalLink,
  FileCode2,
  FolderGit2,
  GitBranch,
  GitMerge,
  GitPullRequest,
  Play,
  Send,
  ShieldCheck,
  User,
  Users,
  X,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { apiClient, type RunRecord, type SpecView } from "../api/client";
import {
  computeElapsedMs,
  formatDurationMs,
  formatRelativeTime,
  isSafeHttpUrl,
} from "../utils/format";
import { MarkdownContent } from "../utils/markdown";
import { isLiveRun } from "../utils/specPartitions";
import {
  BoundaryPausePanel,
  SpecControlBadges,
  SpecHoldCallout,
  formatSuggestedBoundaryCli,
} from "./BoundarySignals";
import { CopyCommand } from "./CopyCommand";
import { ResearchSignalsPanel, ResearchSummaryCard } from "./ResearchSignals";
import { AdeContextBadges, SpecStageBadge } from "./StageBadges";
import { StatusBadge } from "./StatusBadge";

interface SpecDrawerProps {
  spec: SpecView | null;
  runs: RunRecord[];
  allSpecs?: SpecView[];
  showProjectBadge?: boolean;
  researchEventRevision?: number;
  resetRevision?: number;
  onClose: () => void;
  onSelectSpec: (specId: string, projectId?: string | null) => void;
  onOpenRun: (runId: string, projectId?: string | null) => void;
}

type BodyViewMode = "rendered" | "raw";

export function SpecDrawer({
  spec,
  runs,
  allSpecs = [],
  showProjectBadge = false,
  researchEventRevision = 0,
  resetRevision = 0,
  onClose,
  onSelectSpec,
  onOpenRun,
}: SpecDrawerProps) {
  const [fetchedSpec, setFetchedSpec] = useState<SpecView | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [bodyMode, setBodyMode] = useState<BodyViewMode>("rendered");

  const specId = spec?.id ?? null;
  const specProjectId = spec?.project_id ?? null;
  const contractRevision = spec
    ? [
        spec.updated_at ?? "",
        spec.handoff?.spec_sha ?? "",
        spec.file_path ?? "",
      ].join("|")
    : "";

  // Close drawer on Escape key
  useEffect(() => {
    if (!specId) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        onClose();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [specId, onClose]);

  // Lazily fetch full spec contract detail (including body_markdown) via GET /api/specs/{specId}
  // and refetch when the spec's contract revision changes.
  useEffect(() => {
    if (!specId) {
      setFetchedSpec(null);
      setLoadingDetail(false);
      setDetailError(null);
      return;
    }

    let cancelled = false;
    setLoadingDetail(true);
    setDetailError(null);

    void apiClient
      .getSpec(specId, specProjectId || undefined)
      .then((detail) => {
        if (!cancelled) {
          setFetchedSpec(detail);
          setLoadingDetail(false);
          setDetailError(null);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setLoadingDetail(false);
          setDetailError(
            err instanceof Error ? err.message : "Failed to load spec details",
          );
        }
      });

    return () => {
      cancelled = true;
    };
  }, [specId, specProjectId, contractRevision]);

  const activeSpec = useMemo(() => {
    if (!spec) return null;
    if (
      fetchedSpec &&
      fetchedSpec.id === spec.id &&
      (fetchedSpec.project_id ?? null) === (spec.project_id ?? null)
    ) {
      // Overlay live metadata from list snapshots onto the fetched contract detail
      // while preserving fetched body_markdown when compact list snapshots omit it.
      return {
        ...fetchedSpec,
        ...spec,
        body_markdown: spec.body_markdown || fetchedSpec.body_markdown,
      };
    }
    return spec;
  }, [spec, fetchedSpec]);

  const specRuns = useMemo(() => {
    if (!activeSpec) return [];
    const targetProject = activeSpec.project_id ?? null;
    return runs.filter(
      (run) =>
        run.spec_id === activeSpec.id &&
        (run.project_id ?? null) === targetProject,
    );
  }, [runs, activeSpec]);

  const specLookup = useMemo(() => {
    const map = new Map<string, SpecView>();
    const targetProject = activeSpec?.project_id ?? null;
    for (const item of allSpecs) {
      if ((item.project_id ?? null) === targetProject) {
        map.set(item.id, item);
      }
    }
    return map;
  }, [allSpecs, activeSpec?.project_id]);

  if (!activeSpec) return null;

  const executorHost =
    activeSpec.executor_host ?? activeSpec.handoff?.executor_host ?? null;
  const errorExcerpt =
    activeSpec.dispatch_error_excerpt ?? activeSpec.handoff?.error_excerpt ?? null;
  const adeProvider = activeSpec.handoff?.ade_provider ?? null;
  const adeWorkspaceRef = activeSpec.handoff?.ade_workspace_ref ?? null;
  const adeSessionRef = activeSpec.handoff?.ade_session_ref ?? null;
  const hasAdeContext = Boolean(adeProvider || adeWorkspaceRef || adeSessionRef);
  const hasSafePrUrl = isSafeHttpUrl(activeSpec.pr_url);
  const reviewers = activeSpec.reviewers ?? [];
  const dispatchMode = activeSpec.dispatch_mode ?? "any";
  const effectiveSuggestedCli = formatSuggestedBoundaryCli(
    activeSpec.suggested_cli,
    activeSpec.boundary_pause,
  );

  return (
    <div
      className="fixed inset-0 z-40 flex justify-end bg-black/45 backdrop-blur-[2px]"
      role="dialog"
      aria-label={`Spec details ${activeSpec.id}`}
      onClick={onClose}
    >
      <aside
        className="flex h-full w-full max-w-2xl flex-col overflow-y-auto border-l border-[var(--fc-border-strong)] bg-[var(--fc-surface)] p-5 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="fc-hairline-b flex items-start justify-between gap-3 pb-4">
          <div className="min-w-0">
            <div className="mb-1.5 flex flex-wrap items-center gap-2">
              {(showProjectBadge || activeSpec.project_id) &&
              activeSpec.project_id ? (
                <span className="fc-pill fc-pill-neutral fc-mono">
                  <FolderGit2 className="h-3 w-3 opacity-70" />
                  {activeSpec.project_id}
                </span>
              ) : null}
              <span className="fc-mono text-sm font-semibold">
                {activeSpec.id}
              </span>
              {activeSpec.promote_from ? (
                <span className="fc-pill fc-pill-accent uppercase tracking-wider">
                  <GitMerge className="h-3 w-3" />
                  PROMOTE
                </span>
              ) : (
                <StatusBadge value={activeSpec.kind} variant="kind" />
              )}
              <StatusBadge value={activeSpec.status} variant="status" />
              {activeSpec.owner ? (
                <span className="fc-pill fc-pill-neutral fc-mono">
                  <User className="h-3 w-3 opacity-70" />@{activeSpec.owner}
                </span>
              ) : null}
              {activeSpec.active_gate ? (
                <StatusBadge value={activeSpec.active_gate} variant="gate" />
              ) : null}
              <SpecStageBadge spec={activeSpec} />
              <SpecControlBadges spec={activeSpec} />
              {activeSpec.status === "merged" &&
              activeSpec.landed_on_default_branch === false ? (
                <span className="fc-pill fc-pill-amber">
                  <Clock className="h-3 w-3" />
                  Pending promotion
                </span>
              ) : null}
            </div>
            <h2 className="m-0 text-base font-semibold leading-snug">
              {activeSpec.title}
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close spec drawer"
            className="fc-btn !p-1.5"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Orthogonal Read-Only Spec Hold Callout */}
        {activeSpec.held ? (
          <div className="mt-4">
            <SpecHoldCallout spec={activeSpec} />
          </div>
        ) : null}

        {/* Human Gate / Remote Dispatch Failure / Suggested CLI Callout */}
        {(activeSpec.active_gate ||
          activeSpec.boundary_pause ||
          effectiveSuggestedCli ||
          errorExcerpt) && (
          <div className="mt-4 space-y-2 rounded-md border border-[var(--fc-amber-border)] bg-[var(--fc-amber-bg)] p-3">
            {activeSpec.active_gate ? (
              <div className="text-xs font-medium text-[var(--fc-amber)]">
                Needs You —{" "}
                {activeSpec.gate_reason || "Human decision required to proceed."}
              </div>
            ) : (
              <div className="text-xs text-[var(--fc-text-secondary)]">
                Next CLI action
              </div>
            )}
            {executorHost && !activeSpec.boundary_pause?.executor_host ? (
              <div className="fc-mono text-[11px] text-[var(--fc-text-secondary)]">
                Executor host: {executorHost}
              </div>
            ) : null}
            {activeSpec.boundary_pause ? (
              <BoundaryPausePanel pause={activeSpec.boundary_pause} />
            ) : null}
            {activeSpec.research_summary ? (
              <ResearchSummaryCard summary={activeSpec.research_summary} />
            ) : null}
            {errorExcerpt ? (
              <pre className="fc-mono m-0 overflow-x-auto whitespace-pre-wrap rounded border border-[var(--fc-rose-border)] bg-[var(--fc-rose-bg)] p-2 text-[11px] text-[var(--fc-rose)]">
                {errorExcerpt}
              </pre>
            ) : null}
            {effectiveSuggestedCli ? (
              <CopyCommand command={effectiveSuggestedCli} />
            ) : null}
          </div>
        )}

        {/* Optional Read-Only ADE Context Badges */}
        {hasAdeContext && (
          <div className="mt-3 flex flex-wrap items-center gap-1.5">
            <AdeContextBadges
              provider={adeProvider}
              workspaceRef={adeWorkspaceRef}
              sessionRef={adeSessionRef}
            />
          </div>
        )}

        {/* Scoped Read-Only Research Lifecycle, Trial Curve & Gate #5 Panel */}
        {(activeSpec.research != null ||
          activeSpec.research_summary != null ||
          activeSpec.latest_run_phase === "researching" ||
          activeSpec.latest_run_phase === "research_closed") && (
          <div className="mt-4">
            <ResearchSignalsPanel
              key={`${activeSpec.project_id ?? "default"}:${activeSpec.id}`}
              specId={activeSpec.id}
              projectId={activeSpec.project_id ?? null}
              researchEventRevision={researchEventRevision}
              resetRevision={resetRevision}
            />
          </div>
        )}

        {/* Metadata Grid */}
        <div className="mt-4 grid grid-cols-2 gap-3 text-xs">
          <div className="fc-panel-muted p-2.5">
            <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
              Target Branch
            </div>
            <div className="fc-mono flex items-center gap-1.5 font-medium">
              <GitBranch className="h-3.5 w-3.5 shrink-0 opacity-70" />
              <span className="truncate" title={activeSpec.target_branch}>
                {activeSpec.target_branch}
              </span>
            </div>
          </div>

          <div className="fc-panel-muted p-2.5">
            <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
              Contract File
            </div>
            <div className="fc-mono flex items-center gap-1.5 truncate font-medium">
              <FileCode2 className="h-3.5 w-3.5 shrink-0 opacity-70" />
              <span className="truncate" title={activeSpec.file_path}>
                {activeSpec.file_path}
              </span>
            </div>
          </div>

          <div className="fc-panel-muted p-2.5">
            <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
              Owner
            </div>
            <div className="fc-mono flex items-center gap-1.5 font-medium">
              <User className="h-3.5 w-3.5 shrink-0 opacity-70" />
              <span>
                {activeSpec.owner ? `@${activeSpec.owner}` : "Unassigned"}
              </span>
            </div>
          </div>

          <div className="fc-panel-muted p-2.5">
            <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
              Reviewers
            </div>
            <div className="fc-mono flex items-center gap-1.5 font-medium">
              <Users className="h-3.5 w-3.5 shrink-0 opacity-70" />
              <span className="truncate">
                {reviewers.length > 0
                  ? reviewers.map((r) => `@${r}`).join(", ")
                  : "None"}
              </span>
            </div>
          </div>

          <div className="fc-panel-muted p-2.5">
            <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
              Dispatch Mode
            </div>
            <div className="fc-mono flex items-center gap-1.5 font-medium uppercase">
              <Send className="h-3.5 w-3.5 shrink-0 opacity-70" />
              <span>{dispatchMode}</span>
            </div>
          </div>

          <div className="fc-panel-muted p-2.5">
            <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
              Upfront Spec Review
            </div>
            <div className="flex items-center gap-1.5 font-medium">
              <ShieldCheck className="h-3.5 w-3.5 shrink-0 opacity-70" />
              <span>
                {activeSpec.spec_review
                  ? activeSpec.spec_approved
                    ? "Required (Approved)"
                    : "Required (Pending)"
                  : "Not required"}
              </span>
            </div>
          </div>

          <div className="fc-panel-muted col-span-2 p-2.5">
            <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
              Pull Request / Latest Run
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                {activeSpec.pr_number ? (
                  hasSafePrUrl ? (
                    <a
                      href={activeSpec.pr_url!}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="fc-pill fc-pill-accent fc-mono hover:opacity-85"
                    >
                      <GitPullRequest className="h-3 w-3" />
                      <span>PR #{activeSpec.pr_number}</span>
                      <ExternalLink className="h-3 w-3" />
                    </a>
                  ) : (
                    <span className="fc-pill fc-pill-neutral fc-mono">
                      <GitPullRequest className="h-3 w-3" />
                      <span>PR #{activeSpec.pr_number}</span>
                    </span>
                  )
                ) : (
                  <span className="text-[var(--fc-text-muted)]">No PR yet</span>
                )}
                {activeSpec.latest_run_id ? (
                  <span className="fc-mono text-[11px] text-[var(--fc-text-secondary)]">
                    Latest: {activeSpec.latest_run_id}
                  </span>
                ) : null}
              </div>

              {activeSpec.latest_run_id ? (
                <button
                  type="button"
                  onClick={() =>
                    onOpenRun(activeSpec.latest_run_id!, activeSpec.project_id)
                  }
                  className="fc-btn !px-2 !py-0.5 !text-[11px]"
                >
                  <span>Inspect Run</span>
                  <ExternalLink className="h-3 w-3" />
                </button>
              ) : null}
            </div>
          </div>

          {activeSpec.base_branch ? (
            <div className="fc-panel-muted p-2.5">
              <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
                Base Branch
              </div>
              <div className="fc-mono flex items-center gap-1.5 font-medium">
                <GitBranch className="h-3.5 w-3.5 opacity-70" />
                <span>{activeSpec.base_branch}</span>
              </div>
            </div>
          ) : null}

          {activeSpec.merge_strategy ? (
            <div className="fc-panel-muted p-2.5">
              <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
                Merge Strategy
              </div>
              <div className="fc-mono font-medium uppercase">
                {activeSpec.merge_strategy}
              </div>
            </div>
          ) : null}

          {activeSpec.promotion_spec_id ? (
            <div className="fc-panel-muted col-span-2 p-2.5">
              <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
                Promotion Spec
              </div>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <button
                  type="button"
                  aria-label={`Open promotion spec ${activeSpec.promotion_spec_id}`}
                  onClick={() =>
                    onSelectSpec(
                      activeSpec.promotion_spec_id!,
                      activeSpec.project_id,
                    )
                  }
                  className="fc-btn fc-mono !px-2 !py-0.5 !text-xs"
                >
                  <GitMerge className="h-3 w-3 opacity-70" />
                  <span>{activeSpec.promotion_spec_id}</span>
                </button>
                {activeSpec.status === "merged" &&
                activeSpec.landed_on_default_branch === false ? (
                  <span className="fc-pill fc-pill-amber !text-[10px]">
                    Pending promotion
                  </span>
                ) : null}
              </div>
            </div>
          ) : null}
        </div>

        {/* Promotion Integration Details */}
        {activeSpec.promote_from ? (
          <div className="mt-4 space-y-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-[11px] font-medium uppercase tracking-wider text-[var(--fc-text-muted)]">
                Integration Promotion
              </div>
              <span
                className={`fc-pill fc-mono ${
                  activeSpec.branch_total_count > 0 &&
                  activeSpec.branch_merged_count >= activeSpec.branch_total_count
                    ? "fc-pill-emerald"
                    : "fc-pill-blue"
                }`}
              >
                {activeSpec.branch_merged_count}/{activeSpec.branch_total_count}{" "}
                merged
              </span>
            </div>
            <div className="fc-panel-muted space-y-2.5 p-3 text-xs">
              <div className="flex flex-wrap items-center gap-2">
                <span className="fc-pill fc-pill-accent fc-mono max-w-full overflow-hidden">
                  <GitMerge className="h-3 w-3 shrink-0" />
                  <span className="truncate">
                    Promote: {activeSpec.promote_from} -&gt;{" "}
                    {activeSpec.target_branch}
                  </span>
                </span>
                {activeSpec.merge_strategy ? (
                  <span className="fc-pill fc-pill-neutral fc-mono">
                    strategy: {activeSpec.merge_strategy}
                  </span>
                ) : null}
              </div>
              <div>
                <div className="mb-1.5 text-[11px] text-[var(--fc-text-muted)]">
                  Branch Member Specs ({activeSpec.branch_merged_count}/
                  {activeSpec.branch_total_count} merged)
                </div>
                {activeSpec.branch_member_ids &&
                activeSpec.branch_member_ids.length > 0 ? (
                  <div className="flex flex-wrap gap-1.5">
                    {activeSpec.branch_member_ids.map((memberId) => {
                      const isPending =
                        activeSpec.pending_branch_specs?.includes(memberId);
                      return (
                        <button
                          key={memberId}
                          type="button"
                          aria-label={`Open branch member ${memberId}`}
                          onClick={() =>
                            onSelectSpec(memberId, activeSpec.project_id)
                          }
                          className={`fc-btn fc-mono !px-2 !py-0.5 !text-xs ${
                            isPending
                              ? "border-[var(--fc-amber-border)]"
                              : "border-[var(--fc-emerald-border)]"
                          }`}
                        >
                          <span>{memberId}</span>
                          {isPending ? (
                            <span className="text-[10px] text-[var(--fc-amber)]">
                              pending
                            </span>
                          ) : (
                            <span className="text-[10px] text-[var(--fc-emerald)]">
                              merged
                            </span>
                          )}
                        </button>
                      );
                    })}
                  </div>
                ) : (
                  <span className="text-xs text-[var(--fc-text-muted)]">
                    No member specs targeting {activeSpec.promote_from}.
                  </span>
                )}
              </div>
            </div>
          </div>
        ) : null}

        {/* Dependency Navigation Pills */}
        <div className="mt-4 space-y-2.5">
          <div>
            <div className="mb-1 text-[11px] font-medium uppercase tracking-wider text-[var(--fc-text-muted)]">
              Upstream Dependencies (depends_on)
            </div>
            {activeSpec.depends_on && activeSpec.depends_on.length > 0 ? (
              <div className="flex flex-wrap gap-1.5">
                {activeSpec.depends_on.map((depId) => {
                  const isUnmet = activeSpec.unmet_dependencies?.includes(depId);
                  const liveDep = specLookup.get(depId);
                  const statusLabel = isUnmet
                    ? liveDep?.status
                      ? liveDep.status.replaceAll("_", " ")
                      : "unmet"
                    : "merged";

                  return (
                    <button
                      key={depId}
                      type="button"
                      onClick={() => onSelectSpec(depId, activeSpec.project_id)}
                      className={`fc-pill fc-mono cursor-pointer transition-opacity hover:opacity-85 ${
                        isUnmet ? "fc-pill-amber" : "fc-pill-emerald"
                      }`}
                    >
                      <ArrowUpRight className="h-3 w-3" />
                      <span>{depId}</span>
                      <span className="text-[10px] opacity-85">
                        {statusLabel}
                      </span>
                    </button>
                  );
                })}
              </div>
            ) : (
              <span className="text-xs text-[var(--fc-text-muted)]">
                None (root task)
              </span>
            )}
          </div>

          <div>
            <div className="mb-1 text-[11px] font-medium uppercase tracking-wider text-[var(--fc-text-muted)]">
              Downstream Dependents
            </div>
            {activeSpec.dependents && activeSpec.dependents.length > 0 ? (
              <div className="flex flex-wrap gap-1.5">
                {activeSpec.dependents.map((childId) => (
                  <button
                    key={childId}
                    type="button"
                    onClick={() => onSelectSpec(childId, activeSpec.project_id)}
                    className="fc-btn fc-mono !px-2 !py-0.5 !text-xs"
                  >
                    <ArrowDownRight className="h-3 w-3 opacity-70" />
                    <span>{childId}</span>
                  </button>
                ))}
              </div>
            ) : (
              <span className="text-xs text-[var(--fc-text-muted)]">
                No downstream specs blocked on {activeSpec.id}
              </span>
            )}
          </div>
        </div>

        {/* Spec Run History */}
        <div className="mt-4 space-y-2">
          <div className="flex items-center justify-between">
            <div className="text-[11px] font-medium uppercase tracking-wider text-[var(--fc-text-muted)]">
              Run History
            </div>
            <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
              {specRuns.length}
            </span>
          </div>

          {specRuns.length === 0 ? (
            <div className="fc-panel-muted p-2.5 text-xs text-[var(--fc-text-muted)]">
              No runs recorded for {activeSpec.id} yet.
            </div>
          ) : (
            <div className="fc-panel-muted divide-y divide-[var(--fc-border)] overflow-hidden">
              {specRuns.map((run) => {
                const stageTotalMs =
                  (run.coding_ms ?? 0) +
                  (run.review_ms ?? 0) +
                  (run.autofix_ms ?? 0) +
                  (run.verify_ms ?? 0);
                const durationMs =
                  stageTotalMs > 0
                    ? stageTotalMs
                    : isLiveRun(run)
                      ? computeElapsedMs(run.started_at)
                      : 0;
                const relTime = formatRelativeTime(run.started_at);

                return (
                  <button
                    key={`${run.project_id ?? "default"}:${run.id}`}
                    type="button"
                    onClick={() =>
                      onOpenRun(run.id, run.project_id ?? activeSpec.project_id)
                    }
                    className="flex w-full cursor-pointer flex-wrap items-center justify-between gap-2 border-0 bg-transparent px-3 py-2 text-left text-xs transition-colors hover:bg-[var(--fc-surface)]"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <Play className="h-3 w-3 text-[var(--fc-accent)]" />
                      <span className="fc-mono font-semibold text-[var(--fc-text)]">
                        {run.id}
                      </span>
                      <StatusBadge value={run.phase} />
                      <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                        r{run.autofix_round ?? 0}
                      </span>
                    </div>
                    <div className="fc-mono flex items-center gap-2 text-[11px] text-[var(--fc-text-secondary)]">
                      <span>{formatDurationMs(durationMs)}</span>
                      {relTime ? (
                        <span className="text-[var(--fc-text-muted)]">
                          · {relTime}
                        </span>
                      ) : null}
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </div>

        {/* Path Boundaries */}
        <div className="mt-4 space-y-2">
          <div className="text-[11px] font-medium uppercase tracking-wider text-[var(--fc-text-muted)]">
            Execution Boundaries
          </div>
          <div className="fc-panel-muted space-y-1.5 p-2.5 text-xs">
            <div>
              <span className="text-[var(--fc-text-muted)]">Allowed paths: </span>
              {activeSpec.allowed_paths && activeSpec.allowed_paths.length > 0 ? (
                <span className="fc-mono">
                  {activeSpec.allowed_paths.join(", ")}
                </span>
              ) : (
                <span>Unrestricted outside protected_paths</span>
              )}
            </div>
            {activeSpec.authorized_protected_paths &&
            activeSpec.authorized_protected_paths.length > 0 ? (
              <div>
                <span className="text-[var(--fc-text-muted)]">
                  Authorized protected:{" "}
                </span>
                <span className="fc-mono">
                  {activeSpec.authorized_protected_paths.join(", ")}
                </span>
              </div>
            ) : null}
            {activeSpec.verify_cmd ? (
              <div>
                <span className="text-[var(--fc-text-muted)]">
                  Verify override:{" "}
                </span>
                <code className="fc-mono">{activeSpec.verify_cmd}</code>
              </div>
            ) : null}
            {activeSpec.forced_verify_profile ? (
              <div>
                <span className="text-[var(--fc-text-muted)]">
                  Forced verify profile:{" "}
                </span>
                <code className="fc-mono">
                  {activeSpec.forced_verify_profile}
                </code>
              </div>
            ) : null}
          </div>
        </div>

        {/* Markdown Contract Body with Rendered / Raw Toggle */}
        <div className="mt-4 flex-1">
          <div className="mb-1.5 flex items-center justify-between gap-2">
            <div className="text-[11px] font-medium uppercase tracking-wider text-[var(--fc-text-muted)]">
              Contract Body
            </div>
            <div
              role="group"
              aria-label="Contract body display mode"
              className="flex items-center gap-0.5 rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-0.5"
            >
              <button
                type="button"
                aria-pressed={bodyMode === "rendered"}
                onClick={() => setBodyMode("rendered")}
                className={`cursor-pointer rounded border px-2 py-0.5 text-[11px] font-medium transition-colors ${
                  bodyMode === "rendered"
                    ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)]"
                    : "border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                }`}
              >
                Rendered
              </button>
              <button
                type="button"
                aria-pressed={bodyMode === "raw"}
                onClick={() => setBodyMode("raw")}
                className={`cursor-pointer rounded border px-2 py-0.5 text-[11px] font-medium transition-colors ${
                  bodyMode === "raw"
                    ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] text-[var(--fc-text)]"
                    : "border-transparent bg-transparent text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                }`}
              >
                Raw
              </button>
            </div>
          </div>

          {loadingDetail && !activeSpec.body_markdown ? (
            <div className="fc-panel-muted p-3 text-xs text-[var(--fc-text-muted)]">
              Loading contract body...
            </div>
          ) : detailError && !activeSpec.body_markdown ? (
            <div
              role="alert"
              className="rounded-md border border-[var(--fc-rose-border)] bg-[var(--fc-rose-bg)] p-3 text-xs text-[var(--fc-rose)]"
            >
              {detailError}
            </div>
          ) : bodyMode === "raw" ? (
            <pre className="fc-panel-muted fc-mono m-0 overflow-x-auto whitespace-pre-wrap p-3 text-xs leading-relaxed">
              {activeSpec.body_markdown || "No markdown body provided."}
            </pre>
          ) : (
            <MarkdownContent markdown={activeSpec.body_markdown || ""} />
          )}
        </div>
      </aside>
    </div>
  );
}
