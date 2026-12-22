import {
  AlertTriangle,
  ArrowDownRight,
  ArrowUpRight,
  Clock,
  Cpu,
  FolderGit2,
  GitBranch,
  GitMerge,
  GitPullRequest,
  Laptop,
  Search,
  Server,
  User,
} from "lucide-react";
import { useMemo, useState } from "react";
import type { SpecView } from "../api/client";
import { CopyCommand } from "../components/CopyCommand";
import { StatusBadge } from "../components/StatusBadge";

interface BoardViewProps {
  specs: SpecView[];
  showProjectBadge?: boolean;
  onSelectSpec: (specId: string, projectId?: string | null) => void;
  onOpenRun: (runId: string, projectId?: string | null) => void;
}

interface LaneDefinition {
  id: string;
  title: string;
  subtitle: string;
  accentColor: string;
  statuses: Set<string>;
}

const LANES: LaneDefinition[] = [
  {
    id: "draft",
    title: "Draft & Gate",
    subtitle: "Authoring & upfront spec review",
    accentColor: "var(--fc-text-muted)",
    statuses: new Set(["draft", "review_required"]),
  },
  {
    id: "ready",
    title: "Ready",
    subtitle: "Queued for autonomous dispatch",
    accentColor: "var(--fc-accent)",
    statuses: new Set(["ready"]),
  },
  {
    id: "active",
    title: "Active",
    subtitle: "Isolated worktree execution",
    accentColor: "var(--fc-blue)",
    statuses: new Set(["active"]),
  },
  {
    id: "needs_human",
    title: "Needs You",
    subtitle: "High-leverage human decision",
    accentColor: "var(--fc-amber)",
    statuses: new Set(["needs_human"]),
  },
  {
    id: "merged",
    title: "Merged & Closed",
    subtitle: "Archived contracts",
    accentColor: "var(--fc-emerald)",
    statuses: new Set(["merged", "closed"]),
  },
];

function renderStageBadge(spec: SpecView) {
  const stage = spec.handoff_stage ?? spec.handoff?.stage ?? null;
  const host = spec.executor_host ?? spec.handoff?.executor_host ?? null;

  if (stage === "dispatch" || stage === "handoff") {
    const label = host ? `Local Dispatch · ${host}` : "Local Dispatch";
    const isFailed = spec.handoff_state === "needs_human" || spec.active_gate != null;
    return (
      <span
        className={`fc-pill fc-mono ${isFailed ? "fc-pill-rose" : "fc-pill-blue"}`}
      >
        <Laptop className="h-3 w-3" />
        {label}
      </span>
    );
  }
  if (stage === "converge") {
    const label = host ? `Shared Converge · ${host}` : "Shared Converge";
    return (
      <span className="fc-pill fc-pill-accent fc-mono">
        <Server className="h-3 w-3" />
        {label}
      </span>
    );
  }
  return null;
}

function renderAdeBadges(spec: SpecView) {
  const handoff = spec.handoff;
  if (!handoff) return null;
  const provider = handoff.ade_provider;
  const workspaceRef = handoff.ade_workspace_ref;
  const sessionRef = handoff.ade_session_ref;
  if (!provider && !workspaceRef && !sessionRef) return null;

  return (
    <div className="flex flex-wrap items-center gap-1">
      {provider ? (
        <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
          <Cpu className="h-2.5 w-2.5" />
          ADE: {provider}
        </span>
      ) : null}
      {workspaceRef ? (
        <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
          ws: {workspaceRef}
        </span>
      ) : null}
      {sessionRef ? (
        <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
          session: {sessionRef}
        </span>
      ) : null}
    </div>
  );
}

export function BoardView({
  specs,
  showProjectBadge = false,
  onSelectSpec,
  onOpenRun,
}: BoardViewProps) {
  const [kindFilter, setKindFilter] = useState<string>("all");
  const [branchFilter, setBranchFilter] = useState<string>("all");
  const [query, setQuery] = useState<string>("");

  const needsYouSpecs = useMemo(
    () => specs.filter((spec) => spec.active_gate != null),
    [specs],
  );

  const availableBranches = useMemo(() => {
    const branches = new Set<string>();
    for (const spec of specs) {
      if (spec.target_branch) {
        branches.add(spec.target_branch);
      }
      if (spec.promote_from) {
        branches.add(spec.promote_from);
      }
    }
    return Array.from(branches).sort((a, b) => a.localeCompare(b));
  }, [specs]);

  const filteredSpecs = useMemo(() => {
    const q = query.trim().toLowerCase();
    return specs.filter((spec) => {
      if (kindFilter !== "all" && spec.kind !== kindFilter) {
        return false;
      }
      if (
        branchFilter !== "all" &&
        spec.target_branch !== branchFilter &&
        spec.promote_from !== branchFilter
      ) {
        return false;
      }
      if (!q) return true;
      return (
        spec.id.toLowerCase().includes(q) ||
        spec.title.toLowerCase().includes(q) ||
        spec.target_branch.toLowerCase().includes(q) ||
        (spec.promote_from?.toLowerCase().includes(q) ?? false) ||
        (spec.project_id?.toLowerCase().includes(q) ?? false) ||
        (spec.owner?.toLowerCase().includes(q) ?? false) ||
        (spec.executor_host?.toLowerCase().includes(q) ?? false)
      );
    });
  }, [specs, kindFilter, branchFilter, query]);

  return (
    <div className="space-y-4">
      {/* High-Signal Needs You Callout Banner */}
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
                item.dispatch_error_excerpt ?? item.handoff?.error_excerpt ?? null;
              return (
                <div
                  key={`${item.project_id ?? "default"}:${item.id}`}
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
                        {renderStageBadge(item)}
                        {item.owner ? (
                          <span className="fc-pill fc-pill-neutral fc-mono">
                            <User className="h-3 w-3 opacity-70" />@{item.owner}
                          </span>
                        ) : null}
                      </div>
                      {item.latest_run_id ? (
                        <button
                          type="button"
                          onClick={() => onOpenRun(item.latest_run_id!, item.project_id)}
                          className="fc-btn !px-2 !py-0.5 fc-mono !text-[11px]"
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
                    {errorExcerpt ? (
                      <pre className="fc-mono m-0 overflow-x-auto whitespace-pre-wrap rounded border border-[var(--fc-rose-border)] bg-[var(--fc-rose-bg)] p-2 text-[11px] text-[var(--fc-rose)]">
                        {errorExcerpt}
                      </pre>
                    ) : null}
                    {renderAdeBadges(item)}
                  </div>

                  {item.suggested_cli ? (
                    <CopyCommand command={item.suggested_cli} compact />
                  ) : null}
                </div>
              );
            })}
          </div>
        </section>
      )}

      {/* Filter & Search Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div
          className="flex items-center gap-1 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-1"
          role="group"
          aria-label="Filter by kind"
        >
          {["all", "feat", "fix", "refactor", "perf"].map((kind) => {
            const active = kindFilter === kind;
            return (
              <button
                key={kind}
                type="button"
                onClick={() => setKindFilter(kind)}
                className={`cursor-pointer rounded-md border px-2.5 py-1 uppercase text-[11px] transition-all ${
                  active
                    ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] font-semibold text-[var(--fc-text)] shadow-2xs"
                    : "border-transparent bg-transparent font-medium text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                }`}
              >
                {kind}
              </button>
            );
          })}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <label className="fc-panel flex items-center gap-1.5 px-2.5 py-1.5 text-xs">
            <GitBranch className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
            <select
              aria-label="Filter by branch"
              value={branchFilter}
              onChange={(e) => setBranchFilter(e.target.value)}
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

          <div className="fc-panel flex items-center gap-2 px-3 py-1.5">
            <Search className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Filter specs by ID, title, project, owner..."
              aria-label="Search specs"
              className="w-64 border-0 bg-transparent text-xs text-[var(--fc-text)] outline-none placeholder:text-[var(--fc-text-muted)]"
            />
          </div>
        </div>
      </div>

      {/* 5-Column Spec Flow Lanes */}
      <div className="grid gap-3 lg:grid-cols-5">
        {LANES.map((lane) => {
          const laneSpecs = filteredSpecs.filter((spec) =>
            lane.statuses.has(spec.status),
          );
          return (
            <section
              key={lane.id}
              aria-label={`Lane ${lane.title}`}
              className="fc-lane flex min-h-[360px] flex-col"
            >
              <div
                className="h-[2px] w-full"
                style={{ backgroundColor: lane.accentColor, opacity: 0.72 }}
              />
              <header className="fc-hairline-b flex items-center justify-between bg-[var(--fc-surface)] px-3 py-2.5">
                <div>
                  <div className="text-xs font-semibold">{lane.title}</div>
                  <div className="text-[11px] text-[var(--fc-text-muted)]">
                    {lane.subtitle}
                  </div>
                </div>
                <span className="fc-pill fc-pill-neutral fc-mono">
                  {laneSpecs.length}
                </span>
              </header>

              <div className="flex-1 space-y-2.5 p-2.5">
                {laneSpecs.length === 0 ? (
                  <div className="rounded-md border border-dashed border-[var(--fc-border)] py-8 text-center text-xs text-[var(--fc-text-muted)]">
                    No specs
                  </div>
                ) : (
                  laneSpecs.map((spec) => (
                    <article
                      key={`${spec.project_id ?? "default"}:${spec.id}`}
                      onClick={() => onSelectSpec(spec.id, spec.project_id)}
                      className="fc-card fc-card-interactive space-y-2 p-3"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-1.5">
                        <div className="flex flex-wrap items-center gap-1">
                          {showProjectBadge && spec.project_id ? (
                            <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
                              {spec.project_id}
                            </span>
                          ) : null}
                          <span className="fc-mono text-xs font-semibold">
                            {spec.id}
                          </span>
                        </div>
                        <div className="flex items-center gap-1">
                          <StatusBadge value={spec.kind} variant="kind" />
                          {spec.latest_run_phase && spec.status === "active" ? (
                            <StatusBadge value={spec.latest_run_phase} />
                          ) : (
                            <StatusBadge value={spec.status} />
                          )}
                        </div>
                      </div>

                      <div className="text-xs font-medium leading-snug">
                        {spec.title}
                      </div>

                      {/* Stage / Owner / ADE Metadata */}
                      {(spec.owner || spec.handoff_stage || spec.handoff?.stage) && (
                        <div className="flex flex-wrap items-center gap-1">
                          {spec.owner ? (
                            <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
                              @{spec.owner}
                            </span>
                          ) : null}
                          {renderStageBadge(spec)}
                        </div>
                      )}

                      {renderAdeBadges(spec)}

                      {spec.promote_from ? (
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="fc-pill fc-pill-accent fc-mono">
                            <GitMerge className="h-3 w-3" />
                            Promote: {spec.promote_from} -&gt; {spec.target_branch}
                          </span>
                          <span
                            className={`fc-pill fc-mono ${
                              spec.branch_total_count > 0 &&
                              spec.branch_merged_count >= spec.branch_total_count
                                ? "fc-pill-emerald"
                                : "fc-pill-blue"
                            }`}
                          >
                            {spec.branch_merged_count}/{spec.branch_total_count} merged
                          </span>
                        </div>
                      ) : null}

                      {spec.status === "merged" && !spec.landed_on_default_branch ? (
                        <div>
                          <span className="fc-pill fc-pill-amber">
                            <Clock className="h-3 w-3" />
                            Pending promotion
                          </span>
                        </div>
                      ) : null}

                      {spec.active_gate ? (
                        <div>
                          <StatusBadge value={spec.active_gate} variant="gate" />
                        </div>
                      ) : null}

                      <div className="flex flex-wrap items-center gap-2 text-[11px] text-[var(--fc-text-muted)]">
                        <span className="fc-mono inline-flex items-center gap-1">
                          <GitBranch className="h-3 w-3" />
                          {spec.target_branch}
                        </span>
                        {spec.pr_number ? (
                          <span className="fc-mono inline-flex items-center gap-1">
                            <GitPullRequest className="h-3 w-3" />#{spec.pr_number}
                          </span>
                        ) : null}
                        {(spec.autofix_round ?? 0) > 0 ? (
                          <span className="fc-mono text-[var(--fc-amber)]">
                            fix r{spec.autofix_round}
                          </span>
                        ) : null}
                      </div>

                      {/* Inline Dependency Navigation Pills */}
                      {((spec.depends_on && spec.depends_on.length > 0) ||
                        (spec.dependents && spec.dependents.length > 0)) && (
                        <div className="fc-hairline-t flex flex-wrap gap-1 pt-2">
                          {spec.depends_on?.map((depId) => (
                            <button
                              key={`up-${depId}`}
                              type="button"
                              aria-label={`Open upstream dependency ${depId}`}
                              onClick={(e) => {
                                e.stopPropagation();
                                onSelectSpec(depId, spec.project_id);
                              }}
                              className="fc-btn !px-1.5 !py-0.5 fc-mono !text-[10px]"
                              title={`Depends on ${depId}`}
                            >
                              <ArrowUpRight className="h-2.5 w-2.5 opacity-70" />
                              <span>{depId}</span>
                            </button>
                          ))}
                          {spec.dependents?.map((childId) => (
                            <button
                              key={`down-${childId}`}
                              type="button"
                              aria-label={`Open downstream dependent ${childId}`}
                              onClick={(e) => {
                                e.stopPropagation();
                                onSelectSpec(childId, spec.project_id);
                              }}
                              className="fc-btn !px-1.5 !py-0.5 fc-mono !text-[10px]"
                              title={`Blocks ${childId}`}
                            >
                              <ArrowDownRight className="h-2.5 w-2.5 opacity-70" />
                              <span>{childId}</span>
                            </button>
                          ))}
                        </div>
                      )}
                    </article>
                  ))
                )}
              </div>
            </section>
          );
        })}
      </div>
    </div>
  );
}
