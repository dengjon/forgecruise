import {
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  Cpu,
  ExternalLink,
  FolderGit2,
  GitBranch,
  GitMerge,
  GitPullRequest,
  Laptop,
  Play,
  Server,
} from "lucide-react";
import { useMemo, useState } from "react";
import type { SpecView } from "../api/client";
import { formatElapsed, isSafeHttpUrl } from "../utils/format";
import {
  classifyActiveBucket,
  isBlockedReady,
  isPendingPromotion,
  isRunnableReady,
  specKey,
  type PipelineFunnelKey,
  type SpecGroupBy,
} from "../utils/specPartitions";
import type { SpecPartition } from "../utils/urlState";
import { StatusBadge } from "./StatusBadge";

interface SpecTableProps {
  specs: SpecView[];
  partition: SpecPartition;
  groupBy: SpecGroupBy;
  nowMs: number;
  showProjectBadge?: boolean;
  onSelectSpec: (specId: string, projectId?: string | null) => void;
  onOpenRun: (runId: string, projectId?: string | null) => void;
}

interface SpecGroup {
  key: string;
  label: string;
  items: SpecView[];
}

const ACTIVE_BUCKET_ORDER: PipelineFunnelKey[] = [
  "needs_you",
  "active",
  "runnable",
  "blocked",
  "pending_promotion",
];

const ACTIVE_BUCKET_LABELS: Record<PipelineFunnelKey, string> = {
  needs_you: "Needs You",
  active: "Active Execution",
  runnable: "Runnable",
  blocked: "Blocked",
  pending_promotion: "Pending Promotion",
};

function QuickCopyButton({ command }: { command: string }) {
  const [copied, setCopied] = useState(false);

  const handleCopy = async (e: React.MouseEvent) => {
    e.stopPropagation();
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(command);
      }
    } catch {
      // Ignore clipboard failures in restricted contexts
    }
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1400);
  };

  return (
    <button
      type="button"
      onClick={(e) => void handleCopy(e)}
      aria-label={`Copy CLI command: ${command}`}
      title={command}
      className="fc-btn !px-2 !py-0.5 !text-[11px]"
    >
      {copied ? (
        <>
          <Check className="h-3 w-3 text-[var(--fc-emerald)]" />
          <span>Copied</span>
        </>
      ) : (
        <>
          <Copy className="h-3 w-3 opacity-70" />
          <span>Copy CLI</span>
        </>
      )}
    </button>
  );
}

function renderStatusCell(spec: SpecView) {
  if (spec.status === "active" && spec.latest_run_phase) {
    return (
      <div className="flex flex-wrap items-center gap-1">
        <StatusBadge value={spec.latest_run_phase} />
      </div>
    );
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
  return (
    <div className="flex flex-wrap items-center gap-1">
      <StatusBadge value={spec.status} />
      {spec.active_gate ? (
        <StatusBadge value={spec.active_gate} variant="gate" />
      ) : null}
    </div>
  );
}

function renderStageMeta(spec: SpecView) {
  const stage = spec.handoff_stage ?? spec.handoff?.stage ?? null;
  const host = spec.executor_host ?? spec.handoff?.executor_host ?? null;
  const adeProvider = spec.handoff?.ade_provider ?? null;

  if (!stage && !adeProvider) return null;

  return (
    <div className="mt-1 flex flex-wrap items-center gap-1">
      {stage === "dispatch" || stage === "handoff" ? (
        <span
          className={`fc-pill fc-mono !text-[10px] ${
            spec.handoff_state === "needs_human" || spec.active_gate != null
              ? "fc-pill-rose"
              : "fc-pill-blue"
          }`}
        >
          <Laptop className="h-2.5 w-2.5 shrink-0" />
          <span className="truncate">
            {host ? `Local Dispatch · ${host}` : "Local Dispatch"}
          </span>
        </span>
      ) : stage === "converge" ? (
        <span className="fc-pill fc-pill-accent fc-mono !text-[10px]">
          <Server className="h-2.5 w-2.5 shrink-0" />
          <span className="truncate">
            {host ? `Shared Converge · ${host}` : "Shared Converge"}
          </span>
        </span>
      ) : null}
      {adeProvider ? (
        <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
          <Cpu className="h-2.5 w-2.5 shrink-0" />
          ADE: {adeProvider}
        </span>
      ) : null}
    </div>
  );
}

function groupSpecs(
  specs: SpecView[],
  partition: SpecPartition,
  groupBy: SpecGroupBy,
): SpecGroup[] {
  if (groupBy === "flat") {
    return [{ key: "__flat__", label: "All Specs", items: specs }];
  }

  if (groupBy === "status") {
    if (partition === "active") {
      const buckets = new Map<PipelineFunnelKey, SpecView[]>();
      for (const spec of specs) {
        const key = classifyActiveBucket(spec);
        const list = buckets.get(key) ?? [];
        list.push(spec);
        buckets.set(key, list);
      }
      return ACTIVE_BUCKET_ORDER.filter((k) => (buckets.get(k)?.length ?? 0) > 0).map(
        (key) => ({
          key: `status:${key}`,
          label: ACTIVE_BUCKET_LABELS[key],
          items: buckets.get(key) ?? [],
        }),
      );
    }

    if (partition === "draft") {
      return specs.length > 0
        ? [{ key: "status:draft", label: "Draft Pool", items: specs }]
        : [];
    }

    const merged = specs.filter((s) => s.status === "merged");
    const closed = specs.filter((s) => s.status === "closed");
    const groups: SpecGroup[] = [];
    if (merged.length > 0) {
      groups.push({ key: "status:merged", label: "Merged", items: merged });
    }
    if (closed.length > 0) {
      groups.push({ key: "status:closed", label: "Closed", items: closed });
    }
    return groups;
  }

  if (groupBy === "branch") {
    const byBranch = new Map<string, SpecView[]>();
    for (const spec of specs) {
      const stackBranch = spec.promote_from || spec.target_branch || "main";
      const list = byBranch.get(stackBranch) ?? [];
      list.push(spec);
      byBranch.set(stackBranch, list);
    }
    return Array.from(byBranch.entries())
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([branch, items]) => ({
        key: `branch:${branch}`,
        label: branch,
        items,
      }));
  }

  const byOwner = new Map<string, SpecView[]>();
  for (const spec of specs) {
    const owner = spec.owner?.trim() ? `@${spec.owner.trim()}` : "Unassigned";
    const list = byOwner.get(owner) ?? [];
    list.push(spec);
    byOwner.set(owner, list);
  }
  return Array.from(byOwner.entries())
    .sort(([a], [b]) => {
      if (a === "Unassigned") return 1;
      if (b === "Unassigned") return -1;
      return a.localeCompare(b);
    })
    .map(([owner, items]) => ({
      key: `owner:${owner}`,
      label: owner,
      items,
    }));
}

export function SpecTable({
  specs,
  partition,
  groupBy,
  nowMs,
  showProjectBadge = false,
  onSelectSpec,
  onOpenRun,
}: SpecTableProps) {
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>({});

  const groups = useMemo(
    () => groupSpecs(specs, partition, groupBy),
    [specs, partition, groupBy],
  );

  const toggleGroup = (groupKey: string) => {
    setCollapsedGroups((prev) => ({
      ...prev,
      [groupKey]: !prev[groupKey],
    }));
  };

  if (specs.length === 0) {
    return (
      <div className="fc-panel p-10 text-center text-xs text-[var(--fc-text-muted)]">
        No specs match the active partition and filters.
      </div>
    );
  }

  return (
    <div className="space-y-3" data-testid="spec-table">
      {groups.map((group) => {
        const isCollapsed = groupBy !== "flat" && Boolean(collapsedGroups[group.key]);

        return (
          <section
            key={group.key}
            aria-label={`Spec group ${group.label}`}
            className="fc-panel overflow-hidden"
          >
            {groupBy !== "flat" && (
              <header className="fc-hairline-b bg-[var(--fc-surface-recessed)]">
                <button
                  type="button"
                  aria-expanded={!isCollapsed}
                  onClick={() => toggleGroup(group.key)}
                  className="flex w-full cursor-pointer items-center justify-between border-0 bg-transparent px-3.5 py-2 text-left text-xs font-semibold text-[var(--fc-text)] transition-colors hover:bg-[var(--fc-surface-muted)]"
                >
                  <span className="flex items-center gap-2">
                    {isCollapsed ? (
                      <ChevronRight className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
                    ) : (
                      <ChevronDown className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
                    )}
                    <span className={groupBy === "branch" || groupBy === "owner" ? "fc-mono" : ""}>
                      {group.label}
                    </span>
                  </span>
                  <span className="fc-pill fc-pill-neutral fc-mono">
                    {group.items.length}
                  </span>
                </button>
              </header>
            )}

            {!isCollapsed && (
              <div className="overflow-x-auto">
                <table className="w-full min-w-[880px] table-fixed border-collapse text-left text-xs">
                  <thead>
                    <tr className="fc-hairline-b bg-[var(--fc-surface)] text-[11px] font-medium uppercase tracking-wider text-[var(--fc-text-muted)]">
                      <th className="w-[170px] px-3.5 py-2">Status</th>
                      <th className="px-3 py-2">Spec</th>
                      <th className="w-[190px] px-3 py-2">Branch</th>
                      <th className="w-[185px] px-3 py-2">Dependencies</th>
                      <th className="w-[165px] px-3 py-2">Run / PR</th>
                      <th className="w-[100px] px-3.5 py-2 text-right">Owner</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--fc-border)]">
                    {group.items.map((spec) => {
                      const unmet = spec.unmet_dependencies ?? [];
                      const deps = spec.depends_on ?? [];
                      const isPromote = Boolean(spec.promote_from);
                      const promoPct =
                        isPromote && spec.branch_total_count > 0
                          ? Math.min(
                              (spec.branch_merged_count / spec.branch_total_count) *
                                100,
                              100,
                            )
                          : 0;
                      const liveElapsed =
                        spec.status === "active" && spec.latest_run_started_at
                          ? formatElapsed(spec.latest_run_started_at, nowMs)
                          : "";

                      return (
                        <tr
                          key={specKey(spec)}
                          onClick={() => onSelectSpec(spec.id, spec.project_id)}
                          className="fc-table-row cursor-pointer align-middle transition-colors"
                        >
                          {/* Readiness / Status */}
                          <td className="px-3.5 py-2.5">{renderStatusCell(spec)}</td>

                          {/* Spec ID + Kind/Promote + Title */}
                          <td className="min-w-0 px-3 py-2.5">
                            <div className="flex min-w-0 items-center gap-1.5">
                              {showProjectBadge && spec.project_id ? (
                                <span className="fc-pill fc-pill-neutral fc-mono shrink-0 !text-[10px]">
                                  <FolderGit2 className="h-2.5 w-2.5 opacity-70" />
                                  {spec.project_id}
                                </span>
                              ) : null}
                              <span className="fc-mono shrink-0 font-semibold text-[var(--fc-text)]">
                                {spec.id}
                              </span>
                              {isPromote ? (
                                <span className="fc-pill fc-pill-accent shrink-0 uppercase tracking-wider !text-[10px]">
                                  <GitMerge className="h-2.5 w-2.5" />
                                  PROMOTE
                                </span>
                              ) : (
                                <span className="shrink-0">
                                  <StatusBadge value={spec.kind} variant="kind" />
                                </span>
                              )}
                              <span
                                className="min-w-0 flex-1 truncate font-medium text-[var(--fc-text)]"
                                title={spec.title}
                              >
                                {spec.title}
                              </span>
                            </div>
                            {renderStageMeta(spec)}
                          </td>

                          {/* Branch / Promotion target */}
                          <td className="min-w-0 px-3 py-2.5">
                            {isPromote ? (
                              <div className="min-w-0">
                                <span
                                  className="fc-pill fc-pill-accent fc-mono max-w-full overflow-hidden"
                                  title={`Promote: ${spec.promote_from} -> ${spec.target_branch}`}
                                >
                                  <GitMerge className="h-3 w-3 shrink-0" />
                                  <span className="min-w-0 truncate">
                                    {spec.promote_from} -&gt; {spec.target_branch}
                                  </span>
                                </span>
                              </div>
                            ) : (
                              <div
                                className="fc-mono flex min-w-0 items-center gap-1 text-[11px] text-[var(--fc-text-secondary)]"
                                title={spec.target_branch}
                              >
                                <GitBranch className="h-3 w-3 shrink-0 opacity-70" />
                                <span className="min-w-0 truncate">
                                  {spec.target_branch}
                                </span>
                              </div>
                            )}
                          </td>

                          {/* Dependencies / Promotion Progress */}
                          <td className="min-w-0 px-3 py-2.5">
                            {isPromote ? (
                              <div className="space-y-1">
                                <div className="flex items-center justify-between gap-2 text-[11px]">
                                  <span
                                    className={`fc-mono font-medium ${
                                      spec.branch_total_count > 0 &&
                                      spec.branch_merged_count >=
                                        spec.branch_total_count
                                        ? "text-[var(--fc-emerald)]"
                                        : "text-[var(--fc-blue)]"
                                    }`}
                                  >
                                    {spec.branch_merged_count}/
                                    {spec.branch_total_count} merged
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
                            ) : unmet.length > 0 ? (
                              <div className="flex min-w-0 flex-wrap items-center gap-1 text-[11px]">
                                <span className="text-[var(--fc-amber)]">
                                  Waiting on
                                </span>
                                {unmet.map((depId) => (
                                  <button
                                    key={depId}
                                    type="button"
                                    aria-label={`Open upstream dependency ${depId}`}
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      onSelectSpec(depId, spec.project_id);
                                    }}
                                    className="fc-mono cursor-pointer rounded border border-[var(--fc-amber-border)] bg-[var(--fc-amber-bg)] px-1.5 py-0 text-[10.5px] font-medium text-[var(--fc-amber)] hover:opacity-85"
                                  >
                                    {depId}
                                  </button>
                                ))}
                              </div>
                            ) : deps.length > 0 ? (
                              <span
                                className="fc-mono text-[11px] font-medium text-[var(--fc-emerald)]"
                                title={`Dependencies met: ${deps.join(", ")}`}
                              >
                                {deps.length}/{deps.length} met
                              </span>
                            ) : (
                              <span className="text-[11px] text-[var(--fc-text-muted)]">
                                —
                              </span>
                            )}
                          </td>

                          {/* Live Run / PR / Copy CLI */}
                          <td className="min-w-0 px-3 py-2.5">
                            <div className="flex flex-wrap items-center gap-1.5">
                              {spec.latest_run_id ? (
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    onOpenRun(spec.latest_run_id!, spec.project_id);
                                  }}
                                  className="fc-btn fc-mono !px-2 !py-0.5 !text-[11px]"
                                  title={`Open run ${spec.latest_run_id}`}
                                >
                                  <Play className="h-2.5 w-2.5 opacity-75" />
                                  <span>{spec.latest_run_id}</span>
                                  {liveElapsed ? (
                                    <span className="text-[var(--fc-blue)]">
                                      · {liveElapsed}
                                    </span>
                                  ) : null}
                                </button>
                              ) : null}

                              {spec.pr_number ? (
                                isSafeHttpUrl(spec.pr_url) ? (
                                  <a
                                    href={spec.pr_url!}
                                    target="_blank"
                                    rel="noopener noreferrer"
                                    onClick={(e) => e.stopPropagation()}
                                    className="fc-pill fc-pill-neutral fc-mono hover:border-[var(--fc-border-strong)]"
                                    title={spec.pr_url!}
                                  >
                                    <GitPullRequest className="h-3 w-3 opacity-75" />
                                    #{spec.pr_number}
                                    <ExternalLink className="h-2.5 w-2.5 opacity-70" />
                                  </a>
                                ) : (
                                  <span className="fc-pill fc-pill-neutral fc-mono">
                                    <GitPullRequest className="h-3 w-3 opacity-75" />
                                    #{spec.pr_number}
                                  </span>
                                )
                              ) : null}

                              {!spec.latest_run_id &&
                              !spec.pr_number &&
                              spec.suggested_cli ? (
                                <QuickCopyButton command={spec.suggested_cli} />
                              ) : null}

                              {!spec.latest_run_id &&
                              !spec.pr_number &&
                              !spec.suggested_cli ? (
                                <span className="text-[11px] text-[var(--fc-text-muted)]">
                                  —
                                </span>
                              ) : null}
                            </div>
                          </td>

                          {/* Owner */}
                          <td className="px-3.5 py-2.5 text-right">
                            {spec.owner ? (
                              <span
                                className="fc-mono inline-block max-w-full truncate text-[11px] text-[var(--fc-text-secondary)]"
                                title={`@${spec.owner}`}
                              >
                                @{spec.owner}
                              </span>
                            ) : (
                              <span className="text-[11px] text-[var(--fc-text-muted)]">
                                —
                              </span>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        );
      })}
    </div>
  );
}
