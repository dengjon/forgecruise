import {
  ArrowDownRight,
  ArrowUpRight,
  Clock,
  FolderGit2,
  GitBranch,
  GitMerge,
  GitPullRequest,
  Play,
} from "lucide-react";
import { useMemo, useState } from "react";
import type { SpecView } from "../api/client";
import {
  classifyActiveBucket,
  isBlockedReady,
  isPendingPromotion,
  isRunnableReady,
  specKey,
} from "../utils/specPartitions";
import { StatusBadge } from "./StatusBadge";

interface StacksDagViewProps {
  specs: SpecView[];
  defaultBranch?: string;
  showProjectBadge?: boolean;
  onSelectSpec: (specId: string, projectId?: string | null) => void;
  onOpenRun: (runId: string, projectId?: string | null) => void;
}

interface DagStack {
  key: string;
  title: string;
  targetBranch: string;
  isPromotionStack: boolean;
  promotionSpec: SpecView | null;
  mergedCount: number;
  totalCount: number;
  specs: SpecView[];
}

const BUCKET_RANK: Record<string, number> = {
  needs_you: 0,
  active: 1,
  runnable: 2,
  blocked: 3,
  pending_promotion: 4,
};

function buildStacks(specs: SpecView[], defaultBranch: string): DagStack[] {
  const promoByBranch = new Map<string, SpecView>();
  const stackBranches = new Set<string>();

  for (const spec of specs) {
    if (spec.promote_from) {
      promoByBranch.set(spec.promote_from, spec);
      stackBranches.add(spec.promote_from);
    } else if (spec.target_branch && spec.target_branch !== defaultBranch) {
      stackBranches.add(spec.target_branch);
    }
  }

  const assignedKeys = new Set<string>();
  const stacks: DagStack[] = [];

  for (const branch of Array.from(stackBranches).sort((a, b) =>
    a.localeCompare(b),
  )) {
    const promo = promoByBranch.get(branch) ?? null;
    const members = specs.filter(
      (s) =>
        s.target_branch === branch ||
        (promo != null && specKey(s) === specKey(promo)),
    );
    if (members.length === 0) continue;

    for (const m of members) {
      assignedKeys.add(specKey(m));
    }

    const nonPromoMembers = members.filter((m) => !m.promote_from);
    const mergedCount = promo
      ? promo.branch_merged_count
      : nonPromoMembers.filter((m) => m.status === "merged").length;
    const totalCount = promo
      ? Math.max(promo.branch_total_count, nonPromoMembers.length)
      : nonPromoMembers.length;

    stacks.push({
      key: `stack:${branch}`,
      title: branch,
      targetBranch: promo?.target_branch ?? defaultBranch,
      isPromotionStack: true,
      promotionSpec: promo,
      mergedCount,
      totalCount,
      specs: members,
    });
  }

  const standalone = specs.filter((s) => !assignedKeys.has(specKey(s)));
  if (standalone.length > 0) {
    stacks.push({
      key: "stack:__standalone__",
      title: `Standalone (${defaultBranch})`,
      targetBranch: defaultBranch,
      isPromotionStack: false,
      promotionSpec: null,
      mergedCount: standalone.filter((s) => s.status === "merged").length,
      totalCount: standalone.length,
      specs: standalone,
    });
  }

  return stacks;
}

function computeTopologicalColumns(stackSpecs: SpecView[]): SpecView[][] {
  const byId = new Map<string, SpecView>();
  for (const spec of stackSpecs) {
    byId.set(spec.id, spec);
  }

  const memo = new Map<string, number>();

  const depthOf = (id: string, visiting: Set<string>): number => {
    const cached = memo.get(id);
    if (cached !== undefined) return cached;
    if (visiting.has(id)) return 0; // cycle guard

    const spec = byId.get(id);
    if (!spec) return 0;

    visiting.add(id);
    const parents = new Set<string>();
    for (const dep of spec.depends_on ?? []) {
      if (byId.has(dep) && dep !== id) {
        parents.add(dep);
      }
    }
    if (spec.promote_from) {
      for (const memberId of spec.branch_member_ids ?? []) {
        if (byId.has(memberId) && memberId !== id) {
          parents.add(memberId);
        }
      }
      for (const other of stackSpecs) {
        if (other.id !== id && other.target_branch === spec.promote_from) {
          parents.add(other.id);
        }
      }
    }

    let maxParentDepth = -1;
    for (const parentId of parents) {
      maxParentDepth = Math.max(maxParentDepth, depthOf(parentId, visiting));
    }
    visiting.delete(id);

    const depth = maxParentDepth + 1;
    memo.set(id, depth);
    return depth;
  };

  let maxDepth = 0;
  for (const spec of stackSpecs) {
    maxDepth = Math.max(maxDepth, depthOf(spec.id, new Set()));
  }

  const columns: SpecView[][] = Array.from({ length: maxDepth + 1 }, () => []);
  for (const spec of stackSpecs) {
    const colIdx = memo.get(spec.id) ?? 0;
    columns[colIdx].push(spec);
  }

  for (const col of columns) {
    col.sort((a, b) => {
      const rankDiff =
        (BUCKET_RANK[classifyActiveBucket(a)] ?? 9) -
        (BUCKET_RANK[classifyActiveBucket(b)] ?? 9);
      if (rankDiff !== 0) return rankDiff;
      return a.id.localeCompare(b.id);
    });
  }

  return columns;
}

function renderNodeReadiness(spec: SpecView) {
  if (spec.status === "active" && spec.latest_run_phase) {
    return <StatusBadge value={spec.latest_run_phase} />;
  }
  if (isRunnableReady(spec)) {
    return (
      <span className="fc-pill fc-pill-emerald uppercase tracking-wider">
        <span className="inline-block h-1.5 w-1.5 rounded-full bg-[var(--fc-emerald)]" />
        Runnable
      </span>
    );
  }
  if (isBlockedReady(spec)) {
    return (
      <span className="fc-pill fc-pill-neutral uppercase tracking-wider">
        <span className="inline-block h-1.5 w-1.5 rounded-full bg-[var(--fc-text-muted)]" />
        Blocked
      </span>
    );
  }
  if (isPendingPromotion(spec)) {
    return (
      <span className="fc-pill fc-pill-amber uppercase tracking-wider">
        <Clock className="h-3 w-3" />
        Pending Promotion
      </span>
    );
  }
  return <StatusBadge value={spec.status} />;
}

export function StacksDagView({
  specs,
  defaultBranch = "main",
  showProjectBadge = false,
  onSelectSpec,
  onOpenRun,
}: StacksDagViewProps) {
  const [hoveredSpecId, setHoveredSpecId] = useState<string | null>(null);

  const stacks = useMemo(
    () => buildStacks(specs, defaultBranch),
    [specs, defaultBranch],
  );

  const { upstreamGraph, downstreamGraph } = useMemo(() => {
    const up = new Map<string, Set<string>>();
    const down = new Map<string, Set<string>>();

    const addEdge = (fromId: string, toId: string) => {
      if (fromId === toId) return;
      if (!up.has(toId)) up.set(toId, new Set());
      up.get(toId)!.add(fromId);
      if (!down.has(fromId)) down.set(fromId, new Set());
      down.get(fromId)!.add(toId);
    };

    for (const spec of specs) {
      for (const depId of spec.depends_on ?? []) {
        addEdge(depId, spec.id);
      }
      for (const childId of spec.dependents ?? []) {
        addEdge(spec.id, childId);
      }
      if (spec.promote_from) {
        for (const memberId of spec.branch_member_ids ?? []) {
          addEdge(memberId, spec.id);
        }
      }
      if (spec.promotion_spec_id) {
        addEdge(spec.id, spec.promotion_spec_id);
      }
    }

    return { upstreamGraph: up, downstreamGraph: down };
  }, [specs]);

  const { hoveredUpstream, hoveredDownstream } = useMemo(() => {
    const upSet = new Set<string>();
    const downSet = new Set<string>();
    if (!hoveredSpecId) {
      return { hoveredUpstream: upSet, hoveredDownstream: downSet };
    }

    const walk = (
      start: string,
      graph: Map<string, Set<string>>,
      target: Set<string>,
    ) => {
      const queue = Array.from(graph.get(start) ?? []);
      while (queue.length > 0) {
        const next = queue.shift()!;
        if (next === start || target.has(next)) continue;
        target.add(next);
        for (const neighbor of graph.get(next) ?? []) {
          if (!target.has(neighbor)) {
            queue.push(neighbor);
          }
        }
      }
    };

    walk(hoveredSpecId, upstreamGraph, upSet);
    walk(hoveredSpecId, downstreamGraph, downSet);
    return { hoveredUpstream: upSet, hoveredDownstream: downSet };
  }, [hoveredSpecId, upstreamGraph, downstreamGraph]);

  if (specs.length === 0) {
    return (
      <div className="fc-panel p-10 text-center text-xs text-[var(--fc-text-muted)]">
        No active pipeline specs to plot in Stacks &amp; DAG view.
      </div>
    );
  }

  return (
    <div className="space-y-4" data-testid="stacks-dag-view">
      {/* Legend Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[var(--fc-text-secondary)]">
        <span>
          Left-to-right topological dependency depth by integration stack. Hover any node to trace blockers and dependents.
        </span>
        <div className="flex flex-wrap items-center gap-2">
          <span className="fc-pill fc-pill-amber !text-[10.5px]">
            Upstream / Blocker
          </span>
          <span className="fc-pill fc-pill-blue !text-[10.5px]">
            Downstream Dependent
          </span>
        </div>
      </div>

      {stacks.map((stack) => {
        const columns = computeTopologicalColumns(stack.specs);
        const pct =
          stack.totalCount > 0
            ? Math.min((stack.mergedCount / stack.totalCount) * 100, 100)
            : 0;

        return (
          <section
            key={stack.key}
            aria-label={`Stack ${stack.title}`}
            className="fc-panel overflow-hidden"
          >
            <header className="fc-hairline-b flex flex-wrap items-center justify-between gap-3 bg-[var(--fc-surface-recessed)] px-4 py-2.5">
              <div className="flex min-w-0 flex-wrap items-center gap-2">
                {stack.isPromotionStack ? (
                  <span className="fc-pill fc-pill-accent fc-mono max-w-full overflow-hidden">
                    <GitMerge className="h-3 w-3 shrink-0" />
                    <span className="min-w-0 truncate">
                      {stack.title} -&gt; {stack.targetBranch}
                    </span>
                  </span>
                ) : (
                  <span className="fc-pill fc-pill-neutral fc-mono">
                    <GitBranch className="h-3 w-3 shrink-0" />
                    {stack.title}
                  </span>
                )}
                {stack.promotionSpec ? (
                  <button
                    type="button"
                    onClick={() =>
                      onSelectSpec(
                        stack.promotionSpec!.id,
                        stack.promotionSpec!.project_id,
                      )
                    }
                    className="fc-btn fc-mono !px-2 !py-0.5 !text-[11px]"
                  >
                    {stack.promotionSpec.id}
                  </button>
                ) : null}
              </div>

              {stack.isPromotionStack && (
                <div className="flex min-w-[180px] items-center gap-2.5">
                  <div className="fc-meter-track flex-1">
                    <div
                      style={{
                        width: `${pct}%`,
                        backgroundColor:
                          stack.totalCount > 0 &&
                          stack.mergedCount >= stack.totalCount
                            ? "var(--fc-emerald)"
                            : "var(--fc-blue)",
                      }}
                    />
                  </div>
                  <span className="fc-mono shrink-0 text-[11px] font-medium text-[var(--fc-text-secondary)]">
                    {stack.mergedCount}/{stack.totalCount} merged
                  </span>
                </div>
              )}
            </header>

            <div className="overflow-x-auto p-4">
              <div className="flex items-start gap-4">
                {columns.map((columnSpecs, depthIdx) => (
                  <div
                    key={`${stack.key}-col-${depthIdx}`}
                    className="w-64 shrink-0 space-y-2.5"
                    data-dag-depth={depthIdx}
                  >
                    <div className="fc-mono flex items-center justify-between text-[10.5px] uppercase tracking-wider text-[var(--fc-text-muted)]">
                      <span>Stage {depthIdx + 1}</span>
                      <span>{columnSpecs.length}</span>
                    </div>

                    {columnSpecs.map((spec) => {
                      const isSelf = hoveredSpecId === spec.id;
                      const isUpstream = hoveredUpstream.has(spec.id);
                      const isDownstream = hoveredDownstream.has(spec.id);
                      const isDimmed =
                        hoveredSpecId !== null &&
                        !isSelf &&
                        !isUpstream &&
                        !isDownstream;

                      const highlightState = isSelf
                        ? "self"
                        : isUpstream
                          ? "upstream"
                          : isDownstream
                            ? "downstream"
                            : isDimmed
                              ? "dimmed"
                              : "none";

                      const isPromote = Boolean(spec.promote_from);
                      const promoPct =
                        isPromote && spec.branch_total_count > 0
                          ? Math.min(
                              (spec.branch_merged_count /
                                spec.branch_total_count) *
                                100,
                              100,
                            )
                          : 0;

                      const highlightStyle: React.CSSProperties = isSelf
                        ? {
                            borderColor: "var(--fc-accent)",
                            boxShadow: "0 0 0 1px var(--fc-accent)",
                          }
                        : isUpstream
                          ? {
                              borderColor: "var(--fc-amber)",
                              boxShadow: "0 0 0 1px var(--fc-amber)",
                            }
                          : isDownstream
                            ? {
                                borderColor: "var(--fc-blue)",
                                boxShadow: "0 0 0 1px var(--fc-blue)",
                              }
                            : isDimmed
                              ? { opacity: 0.45 }
                              : {};

                      return (
                        <article
                          key={specKey(spec)}
                          data-dag-node={spec.id}
                          data-highlight={highlightState}
                          onMouseEnter={() => setHoveredSpecId(spec.id)}
                          onMouseLeave={() => setHoveredSpecId(null)}
                          onClick={() => onSelectSpec(spec.id, spec.project_id)}
                          className="fc-card cursor-pointer space-y-2 overflow-hidden p-3 transition-[border-color,box-shadow,opacity] duration-150"
                          style={highlightStyle}
                        >
                          <div className="flex flex-wrap items-center justify-between gap-1.5">
                            <div className="flex min-w-0 items-center gap-1">
                              {showProjectBadge && spec.project_id ? (
                                <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
                                  <FolderGit2 className="h-2.5 w-2.5 opacity-70" />
                                  {spec.project_id}
                                </span>
                              ) : null}
                              <span className="fc-mono text-xs font-semibold">
                                {spec.id}
                              </span>
                            </div>
                            {renderNodeReadiness(spec)}
                          </div>

                          <div
                            className="line-clamp-2 text-xs font-medium leading-snug text-[var(--fc-text)]"
                            title={spec.title}
                          >
                            {spec.title}
                          </div>

                          {isPromote ? (
                            <div className="space-y-1">
                              <div className="flex items-center justify-between gap-1 text-[10.5px]">
                                <span className="fc-pill fc-pill-accent fc-mono max-w-[165px] overflow-hidden !text-[10px]">
                                  <GitMerge className="h-2.5 w-2.5 shrink-0" />
                                  <span className="truncate">
                                    PROMOTE
                                  </span>
                                </span>
                                <span className="fc-mono text-[var(--fc-text-secondary)]">
                                  {spec.branch_merged_count}/
                                  {spec.branch_total_count}
                                </span>
                              </div>
                              <div className="fc-meter-track">
                                <div
                                  style={{
                                    width: `${promoPct}%`,
                                    backgroundColor:
                                      spec.branch_total_count > 0 &&
                                      spec.branch_merged_count >=
                                        spec.branch_total_count
                                        ? "var(--fc-emerald)"
                                        : "var(--fc-blue)",
                                  }}
                                />
                              </div>
                            </div>
                          ) : null}

                          <div className="flex flex-wrap items-center justify-between gap-1.5 text-[11px] text-[var(--fc-text-muted)]">
                            <div className="flex items-center gap-1.5">
                              {!isPromote && (
                                <StatusBadge value={spec.kind} variant="kind" />
                              )}
                              {spec.owner ? (
                                <span className="fc-mono">@{spec.owner}</span>
                              ) : null}
                            </div>
                            <div className="flex items-center gap-1.5">
                              {spec.pr_number ? (
                                <span className="fc-mono inline-flex items-center gap-0.5">
                                  <GitPullRequest className="h-3 w-3" />#
                                  {spec.pr_number}
                                </span>
                              ) : null}
                              {spec.latest_run_id ? (
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    onOpenRun(
                                      spec.latest_run_id!,
                                      spec.project_id,
                                    );
                                  }}
                                  className="fc-btn fc-mono !px-1.5 !py-0 !text-[10px]"
                                >
                                  <Play className="h-2.5 w-2.5" />
                                  {spec.latest_run_id}
                                </button>
                              ) : null}
                            </div>
                          </div>

                          {((spec.unmet_dependencies?.length ?? 0) > 0 ||
                            (spec.dependents?.length ?? 0) > 0) && (
                            <div className="fc-hairline-t flex flex-wrap items-center gap-1 pt-1.5">
                              {spec.unmet_dependencies?.map((depId) => (
                                <span
                                  key={`blk-${depId}`}
                                  className="fc-pill fc-pill-amber fc-mono !px-1.5 !py-0 !text-[10px]"
                                  title={`Blocked by ${depId}`}
                                >
                                  <ArrowUpRight className="h-2.5 w-2.5" />
                                  {depId}
                                </span>
                              ))}
                              {spec.dependents?.map((childId) => (
                                <span
                                  key={`dep-${childId}`}
                                  className="fc-pill fc-pill-blue fc-mono !px-1.5 !py-0 !text-[10px]"
                                  title={`Unblocks ${childId}`}
                                >
                                  <ArrowDownRight className="h-2.5 w-2.5" />
                                  {childId}
                                </span>
                              ))}
                            </div>
                          )}
                        </article>
                      );
                    })}
                  </div>
                ))}
              </div>
            </div>
          </section>
        );
      })}
    </div>
  );
}
