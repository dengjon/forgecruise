import {
  AlertTriangle,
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
  isLiveSpec,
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
  projectId: string | null;
  title: string;
  targetBranch: string | null;
  isPromotionStack: boolean;
  hasBranchProgress: boolean;
  promotionSpec: SpecView | null;
  mergedCount: number;
  totalCount: number;
  specs: SpecView[];
}

type CycleState = "none" | "self-loop" | "cycle" | "cycle-blocked";

interface DagColumn {
  key: string;
  label: string;
  depthIdx: number;
  isCycleColumn: boolean;
  specs: SpecView[];
}

interface DagLayout {
  columns: DagColumn[];
  cycleStateByKey: Map<string, CycleState>;
  hasCycles: boolean;
}

const BUCKET_RANK: Record<string, number> = {
  needs_you: 0,
  active: 1,
  runnable: 2,
  blocked: 3,
  pending_promotion: 4,
};

function projectScopeOf(projectId?: string | null): string {
  return projectId ?? "default";
}

function stackMapKey(
  projectId: string | null | undefined,
  branch: string,
): string {
  return `${projectScopeOf(projectId)}\0${branch}`;
}

function resolveSpecDefaultBranch(
  spec: SpecView,
  fallbackDefaultBranch: string,
): string {
  const perSpec = spec.project_default_branch?.trim();
  if (perSpec) return perSpec;
  const fallback = fallbackDefaultBranch.trim();
  if (fallback && fallback !== "multi") return fallback;
  return "main";
}

function promotionMemberIdSet(promo: SpecView): Set<string> | null {
  if (Array.isArray(promo.branch_member_ids)) {
    return new Set(promo.branch_member_ids);
  }
  return null;
}

function buildStacks(specs: SpecView[], fallbackDefaultBranch: string): DagStack[] {
  const assignedKeys = new Set<string>();
  const stacks: DagStack[] = [];

  // 1. Build stacks owned by explicit promotion specs using actual promotion member IDs
  const promoSpecs = specs
    .filter((s) => Boolean(s.promote_from))
    .sort((a, b) => {
      const branchDiff = (a.promote_from ?? "").localeCompare(
        b.promote_from ?? "",
      );
      if (branchDiff !== 0) return branchDiff;
      const projDiff = projectScopeOf(a.project_id).localeCompare(
        projectScopeOf(b.project_id),
      );
      if (projDiff !== 0) return projDiff;
      return a.id.localeCompare(b.id);
    });

  for (const promo of promoSpecs) {
    const branch = promo.promote_from!;
    const projectId = promo.project_id ?? null;
    const projectScope = projectScopeOf(projectId);
    const explicitMembers = promotionMemberIdSet(promo);

    const members = specs.filter((s) => {
      if (projectScopeOf(s.project_id) !== projectScope) return false;
      if (specKey(s) === specKey(promo)) return true;
      if (assignedKeys.has(specKey(s))) return false;
      if (explicitMembers !== null) {
        return explicitMembers.has(s.id);
      }
      return !s.promote_from && s.target_branch === branch;
    });

    for (const m of members) {
      assignedKeys.add(specKey(m));
    }

    const nonPromoMembers = members.filter((m) => specKey(m) !== specKey(promo));
    const mergedCount = promo.branch_merged_count;
    const totalCount = Math.max(promo.branch_total_count, nonPromoMembers.length);

    stacks.push({
      key: `stack:${projectScope}:${branch}:${promo.id}`,
      projectId,
      title: branch,
      targetBranch:
        promo.target_branch ||
        resolveSpecDefaultBranch(promo, fallbackDefaultBranch),
      isPromotionStack: true,
      hasBranchProgress: true,
      promotionSpec: promo,
      mergedCount,
      totalCount,
      specs: members,
    });
  }

  // 2. Group remaining specs targeting non-default integration branches per project
  interface BranchEntry {
    projectScope: string;
    projectId: string | null;
    branch: string;
  }
  const unpromotedBranches = new Map<string, BranchEntry>();

  for (const spec of specs) {
    if (assignedKeys.has(specKey(spec))) continue;
    const specDefaultBranch = resolveSpecDefaultBranch(
      spec,
      fallbackDefaultBranch,
    );
    if (spec.target_branch && spec.target_branch !== specDefaultBranch) {
      const projectId = spec.project_id ?? null;
      const projectScope = projectScopeOf(projectId);
      const mapKey = stackMapKey(projectId, spec.target_branch);
      if (!unpromotedBranches.has(mapKey)) {
        unpromotedBranches.set(mapKey, {
          projectScope,
          projectId,
          branch: spec.target_branch,
        });
      }
    }
  }

  const sortedUnpromoted = Array.from(unpromotedBranches.values()).sort(
    (a, b) => {
      const branchDiff = a.branch.localeCompare(b.branch);
      if (branchDiff !== 0) return branchDiff;
      return a.projectScope.localeCompare(b.projectScope);
    },
  );

  for (const entry of sortedUnpromoted) {
    const members = specs.filter(
      (s) =>
        !assignedKeys.has(specKey(s)) &&
        projectScopeOf(s.project_id) === entry.projectScope &&
        !s.promote_from &&
        s.target_branch === entry.branch,
    );
    if (members.length === 0) continue;

    for (const m of members) {
      assignedKeys.add(specKey(m));
    }

    stacks.push({
      key: `stack:${entry.projectScope}:${entry.branch}`,
      projectId: entry.projectId,
      title: entry.branch,
      targetBranch: null,
      isPromotionStack: false,
      hasBranchProgress: true,
      promotionSpec: null,
      mergedCount: members.filter((m) => m.status === "merged").length,
      totalCount: members.length,
      specs: members,
    });
  }

  // 3. Collect remaining standalone specs targeting each project's own default branch
  const standalone = specs.filter((s) => !assignedKeys.has(specKey(s)));
  if (standalone.length > 0) {
    const distinctDefaultBranches = Array.from(
      new Set(
        standalone.map((s) =>
          resolveSpecDefaultBranch(s, fallbackDefaultBranch),
        ),
      ),
    );
    const singleDefault =
      distinctDefaultBranches.length === 1 ? distinctDefaultBranches[0] : null;
    stacks.push({
      key: "stack:__standalone__",
      projectId: null,
      title: singleDefault
        ? `Standalone (${singleDefault})`
        : "Standalone (Default Branches)",
      targetBranch: null,
      isPromotionStack: false,
      hasBranchProgress: false,
      promotionSpec: null,
      mergedCount: standalone.filter((s) => s.status === "merged").length,
      totalCount: standalone.length,
      specs: standalone,
    });
  }

  return stacks;
}

function sortSpecColumn(items: SpecView[]): void {
  items.sort((a, b) => {
    const rankDiff =
      (BUCKET_RANK[classifyActiveBucket(a)] ?? 9) -
      (BUCKET_RANK[classifyActiveBucket(b)] ?? 9);
    if (rankDiff !== 0) return rankDiff;
    const idDiff = a.id.localeCompare(b.id);
    if (idDiff !== 0) return idDiff;
    return projectScopeOf(a.project_id).localeCompare(
      projectScopeOf(b.project_id),
    );
  });
}

function canReachSelf(
  start: string,
  children: Map<string, Set<string>>,
  allowed: Set<string>,
): boolean {
  const visited = new Set<string>();
  const queue = Array.from(children.get(start) ?? []).filter((n) =>
    allowed.has(n),
  );
  while (queue.length > 0) {
    const curr = queue.shift()!;
    if (curr === start) return true;
    if (visited.has(curr)) continue;
    visited.add(curr);
    for (const next of children.get(curr) ?? []) {
      if (allowed.has(next) && !visited.has(next)) {
        queue.push(next);
      }
    }
  }
  return false;
}

function computeDagLayout(stackSpecs: SpecView[]): DagLayout {
  const byKey = new Map<string, SpecView>();
  const parents = new Map<string, Set<string>>();
  const children = new Map<string, Set<string>>();
  const selfLoops = new Set<string>();

  for (const spec of stackSpecs) {
    const k = specKey(spec);
    byKey.set(k, spec);
    parents.set(k, new Set());
    children.set(k, new Set());
  }

  const addDependencyEdge = (parentKey: string, childKey: string) => {
    if (!byKey.has(parentKey) || !byKey.has(childKey)) return;
    if (parentKey === childKey) {
      selfLoops.add(childKey);
      return;
    }
    parents.get(childKey)!.add(parentKey);
    children.get(parentKey)!.add(childKey);
  };

  for (const spec of stackSpecs) {
    const childKey = specKey(spec);
    const specProjectScope = projectScopeOf(spec.project_id);

    for (const dep of spec.depends_on ?? []) {
      const depKey = specKey({ id: dep, project_id: spec.project_id });
      addDependencyEdge(depKey, childKey);
    }

    if (spec.promote_from) {
      const explicitMembers = promotionMemberIdSet(spec);
      if (explicitMembers !== null) {
        for (const memberId of explicitMembers) {
          const memberKey = specKey({
            id: memberId,
            project_id: spec.project_id,
          });
          if (memberKey !== childKey) {
            addDependencyEdge(memberKey, childKey);
          }
        }
      } else {
        for (const other of stackSpecs) {
          const otherKey = specKey(other);
          if (
            otherKey !== childKey &&
            projectScopeOf(other.project_id) === specProjectScope &&
            !other.promote_from &&
            other.target_branch === spec.promote_from
          ) {
            addDependencyEdge(otherKey, childKey);
          }
        }
      }
    }
  }

  // Kahn's topological layering guarantees non-empty Stage 1..N for all acyclic nodes
  const inDegree = new Map<string, number>();
  const depth = new Map<string, number>();
  const queue: string[] = [];

  for (const k of byKey.keys()) {
    const deg = parents.get(k)!.size + (selfLoops.has(k) ? 1 : 0);
    inDegree.set(k, deg);
    if (deg === 0) {
      depth.set(k, 0);
      queue.push(k);
    }
  }

  const resolved = new Set<string>();
  while (queue.length > 0) {
    const u = queue.shift()!;
    resolved.add(u);
    const uDepth = depth.get(u) ?? 0;
    for (const v of children.get(u) ?? []) {
      depth.set(v, Math.max(depth.get(v) ?? 0, uDepth + 1));
      const nextDeg = (inDegree.get(v) ?? 1) - 1;
      inDegree.set(v, nextDeg);
      if (nextDeg === 0) {
        queue.push(v);
      }
    }
  }

  const cycleStateByKey = new Map<string, CycleState>();
  const remainingKeys = new Set<string>();

  for (const k of byKey.keys()) {
    if (resolved.has(k)) {
      cycleStateByKey.set(k, "none");
    } else {
      remainingKeys.add(k);
    }
  }

  for (const k of remainingKeys) {
    if (selfLoops.has(k)) {
      cycleStateByKey.set(k, "self-loop");
    } else if (canReachSelf(k, children, remainingKeys)) {
      cycleStateByKey.set(k, "cycle");
    } else {
      cycleStateByKey.set(k, "cycle-blocked");
    }
  }

  const columnsByDepth = new Map<number, SpecView[]>();
  for (const k of resolved) {
    const d = depth.get(k) ?? 0;
    const list = columnsByDepth.get(d) ?? [];
    list.push(byKey.get(k)!);
    columnsByDepth.set(d, list);
  }

  const sortedDepths = Array.from(columnsByDepth.keys()).sort((a, b) => a - b);
  const columns: DagColumn[] = sortedDepths.map((d, idx) => {
    const items = columnsByDepth.get(d) ?? [];
    sortSpecColumn(items);
    return {
      key: `stage-${idx}`,
      label: `Stage ${idx + 1}`,
      depthIdx: idx,
      isCycleColumn: false,
      specs: items,
    };
  });

  if (remainingKeys.size > 0) {
    const cycleRank: Record<CycleState, number> = {
      "self-loop": 0,
      cycle: 1,
      "cycle-blocked": 2,
      none: 3,
    };
    const cycleSpecs = Array.from(remainingKeys).map((k) => byKey.get(k)!);
    cycleSpecs.sort((a, b) => {
      const stateDiff =
        cycleRank[cycleStateByKey.get(specKey(a)) ?? "none"] -
        cycleRank[cycleStateByKey.get(specKey(b)) ?? "none"];
      if (stateDiff !== 0) return stateDiff;
      return a.id.localeCompare(b.id);
    });
    columns.push({
      key: "cycle-blocked",
      label: "Cycle / Blocked",
      depthIdx: columns.length,
      isCycleColumn: true,
      specs: cycleSpecs,
    });
  }

  return {
    columns,
    cycleStateByKey,
    hasCycles: remainingKeys.size > 0,
  };
}

function renderNodeReadiness(spec: SpecView) {
  if (isLiveSpec(spec) && spec.latest_run_phase) {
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

function renderCycleBadge(cycleState: CycleState) {
  if (cycleState === "self-loop") {
    return (
      <span className="fc-pill fc-pill-rose !text-[10px]">
        <AlertTriangle className="h-2.5 w-2.5" />
        Self-Loop Cycle
      </span>
    );
  }
  if (cycleState === "cycle") {
    return (
      <span className="fc-pill fc-pill-rose !text-[10px]">
        <AlertTriangle className="h-2.5 w-2.5" />
        Dependency Cycle
      </span>
    );
  }
  if (cycleState === "cycle-blocked") {
    return (
      <span className="fc-pill fc-pill-amber !text-[10px]">
        <AlertTriangle className="h-2.5 w-2.5" />
        Blocked by Cycle
      </span>
    );
  }
  return null;
}

export function StacksDagView({
  specs,
  defaultBranch = "main",
  showProjectBadge = false,
  onSelectSpec,
  onOpenRun,
}: StacksDagViewProps) {
  const [hoveredSpecKey, setHoveredSpecKey] = useState<string | null>(null);

  const stacks = useMemo(
    () => buildStacks(specs, defaultBranch),
    [specs, defaultBranch],
  );

  const { upstreamGraph, downstreamGraph } = useMemo(() => {
    const up = new Map<string, Set<string>>();
    const down = new Map<string, Set<string>>();

    const addEdge = (fromKey: string, toKey: string) => {
      if (fromKey === toKey) return;
      if (!up.has(toKey)) up.set(toKey, new Set());
      up.get(toKey)!.add(fromKey);
      if (!down.has(fromKey)) down.set(fromKey, new Set());
      down.get(fromKey)!.add(toKey);
    };

    for (const spec of specs) {
      const currentKey = specKey(spec);
      const specProjectScope = projectScopeOf(spec.project_id);
      for (const depId of spec.depends_on ?? []) {
        addEdge(specKey({ id: depId, project_id: spec.project_id }), currentKey);
      }
      for (const childId of spec.dependents ?? []) {
        addEdge(
          currentKey,
          specKey({ id: childId, project_id: spec.project_id }),
        );
      }
      if (spec.promote_from) {
        const explicitMembers = promotionMemberIdSet(spec);
        if (explicitMembers !== null) {
          for (const memberId of explicitMembers) {
            addEdge(
              specKey({ id: memberId, project_id: spec.project_id }),
              currentKey,
            );
          }
        } else {
          for (const other of specs) {
            if (
              projectScopeOf(other.project_id) === specProjectScope &&
              !other.promote_from &&
              other.target_branch === spec.promote_from
            ) {
              addEdge(specKey(other), currentKey);
            }
          }
        }
      }
      if (spec.promotion_spec_id) {
        addEdge(
          currentKey,
          specKey({ id: spec.promotion_spec_id, project_id: spec.project_id }),
        );
      }
    }

    return { upstreamGraph: up, downstreamGraph: down };
  }, [specs]);

  const { hoveredUpstream, hoveredDownstream } = useMemo(() => {
    const upSet = new Set<string>();
    const downSet = new Set<string>();
    if (!hoveredSpecKey) {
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

    walk(hoveredSpecKey, upstreamGraph, upSet);
    walk(hoveredSpecKey, downstreamGraph, downSet);
    return { hoveredUpstream: upSet, hoveredDownstream: downSet };
  }, [hoveredSpecKey, upstreamGraph, downstreamGraph]);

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
        const { columns, cycleStateByKey, hasCycles } = computeDagLayout(
          stack.specs,
        );
        const pct =
          stack.totalCount > 0
            ? Math.min((stack.mergedCount / stack.totalCount) * 100, 100)
            : 0;

        return (
          <section
            key={stack.key}
            aria-label={
              showProjectBadge && stack.projectId
                ? `Stack ${stack.projectId} ${stack.title}`
                : `Stack ${stack.title}`
            }
            className="fc-panel overflow-hidden"
          >
            <header className="fc-hairline-b flex flex-wrap items-center justify-between gap-3 bg-[var(--fc-surface-recessed)] px-4 py-2.5">
              <div className="flex min-w-0 flex-wrap items-center gap-2">
                {showProjectBadge && stack.projectId ? (
                  <span className="fc-pill fc-pill-neutral fc-mono">
                    <FolderGit2 className="h-3 w-3 opacity-70" />
                    {stack.projectId}
                  </span>
                ) : null}
                {stack.isPromotionStack && stack.targetBranch ? (
                  <span className="fc-pill fc-pill-accent fc-mono max-w-full overflow-hidden">
                    <GitMerge className="h-3 w-3 shrink-0" />
                    <span className="min-w-0 truncate">
                      {stack.title} -&gt; {stack.targetBranch}
                    </span>
                  </span>
                ) : (
                  <span className="fc-pill fc-pill-neutral fc-mono max-w-full overflow-hidden">
                    <GitBranch className="h-3 w-3 shrink-0" />
                    <span className="min-w-0 truncate">{stack.title}</span>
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
                {hasCycles ? (
                  <span className="fc-pill fc-pill-rose !text-[10.5px]">
                    <AlertTriangle className="h-3 w-3" />
                    Dependency cycle detected
                  </span>
                ) : null}
              </div>

              {stack.hasBranchProgress && (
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
                {columns.map((column) => (
                  <div
                    key={`${stack.key}-${column.key}`}
                    className="w-64 shrink-0 space-y-2.5"
                    data-dag-depth={column.depthIdx}
                    data-dag-cycle-col={column.isCycleColumn ? "true" : undefined}
                  >
                    <div className="fc-mono flex items-center justify-between text-[10.5px] uppercase tracking-wider text-[var(--fc-text-muted)]">
                      <span
                        className={
                          column.isCycleColumn
                            ? "font-semibold text-[var(--fc-rose)]"
                            : undefined
                        }
                      >
                        {column.label}
                      </span>
                      <span>{column.specs.length}</span>
                    </div>

                    {column.specs.map((spec) => {
                      const currentKey = specKey(spec);
                      const cycleState =
                        cycleStateByKey.get(currentKey) ?? "none";
                      const isSelf = hoveredSpecKey === currentKey;
                      const isUpstream = hoveredUpstream.has(currentKey);
                      const isDownstream = hoveredDownstream.has(currentKey);
                      const isDimmed =
                        hoveredSpecKey !== null &&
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
                              : cycleState === "self-loop" ||
                                  cycleState === "cycle"
                                ? { borderColor: "var(--fc-rose-border)" }
                                : {};

                      return (
                        <article
                          key={currentKey}
                          data-dag-node={spec.id}
                          data-dag-key={currentKey}
                          data-highlight={highlightState}
                          data-cycle-state={cycleState}
                          onMouseEnter={() => setHoveredSpecKey(currentKey)}
                          onMouseLeave={() => setHoveredSpecKey(null)}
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

                          {cycleState !== "none" ? (
                            <div className="flex flex-wrap items-center gap-1">
                              {renderCycleBadge(cycleState)}
                            </div>
                          ) : null}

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
                                  <span className="truncate">PROMOTE</span>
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
