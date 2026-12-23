import {
  AlertTriangle,
  FileCode2,
  GitBranch,
  Network,
  ShieldAlert,
} from "lucide-react";
import { useMemo } from "react";
import type {
  DependencyEdgeChange,
  FileDiffStat,
  ReviewFinding,
  StructuralDiff,
} from "../api/client";

interface ChangedFilesPanelProps {
  changedFiles: string[];
  diffStats: FileDiffStat[];
  findings: ReviewFinding[];
  structuralDiff?: StructuralDiff | null;
}

interface NormalizedFileEntry {
  path: string;
  layer: string;
  additions: number;
  deletions: number;
  status: string;
  isProtected: boolean;
  outsideAllowed: boolean;
  hasLineStats: boolean;
}

const STATUS_BADGE: Record<string, { label: string; className: string }> = {
  added: { label: "A", className: "fc-pill fc-pill-emerald fc-mono !text-[10px]" },
  modified: { label: "M", className: "fc-pill fc-pill-blue fc-mono !text-[10px]" },
  deleted: { label: "D", className: "fc-pill fc-pill-rose fc-mono !text-[10px]" },
  renamed: { label: "R", className: "fc-pill fc-pill-amber fc-mono !text-[10px]" },
};

const SYMBOL_CHANGE_STYLE: Record<string, string> = {
  added: "fc-pill fc-pill-emerald fc-mono !text-[10px]",
  modified: "fc-pill fc-pill-blue fc-mono !text-[10px]",
  removed: "fc-pill fc-pill-rose fc-mono !text-[10px]",
};

function inferLayerFallback(path: string): string {
  const parts = path.replace(/^\.\//, "").split("/");
  if (parts[0] === "forgecruise" && parts.length > 2) return parts[1];
  if (parts[0] === "web") return "web";
  if (parts[0] === "tests") return "tests";
  if (parts[0] === "docs") return "docs";
  return parts.length > 1 ? parts[0] : "root";
}

function compactModuleLabel(moduleId: string, maxLen = 22): string {
  const trimmed = moduleId.replace(/^forgecruise\./, "");
  if (trimmed.length <= maxLen) return trimmed;
  return `…${trimmed.slice(-(maxLen - 1))}`;
}

function BlastRadiusTopologySvg({
  structuralDiff,
}: {
  structuralDiff: StructuralDiff;
}) {
  const blast = structuralDiff.blast_radius;
  const hop2 = (blast?.impacted_depth_2 ?? []).slice(0, 5);
  const hop1 = (blast?.impacted_depth_1 ?? []).slice(0, 5);
  const direct = (blast?.direct_modules ?? []).slice(0, 5);
  const addedEdges: DependencyEdgeChange[] = (
    structuralDiff.dependency_changes ?? []
  )
    .filter((edge) => edge.change_type === "added")
    .slice(0, 5);
  const targets = Array.from(new Set(addedEdges.map((edge) => edge.target)));

  const maxRows = Math.max(hop2.length, hop1.length, direct.length, targets.length, 1);
  const rowHeight = 32;
  const height = Math.max(88, maxRows * rowHeight + 36);
  const width = 680;

  const colX = {
    hop2: 14,
    hop1: 182,
    direct: 350,
    target: 518,
  };
  const nodeW = 148;
  const nodeH = 22;

  const yPos = (idx: number, count: number) => {
    const span = count * rowHeight;
    const start = (height - span) / 2 + 12;
    return start + idx * rowHeight;
  };

  return (
    <div className="overflow-x-auto rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] p-2">
      <svg
        data-testid="blast-radius-svg"
        viewBox={`0 0 ${width} ${height}`}
        className="h-auto w-full min-w-[540px]"
        role="img"
        aria-label="Structural blast radius topology"
      >
        <text x={colX.hop2} y={14} fontSize={9.5} fill="var(--fc-text-muted)" fontWeight={600}>
          HOP-2 UPSTREAM ({blast?.impacted_depth_2?.length ?? 0})
        </text>
        <text x={colX.hop1} y={14} fontSize={9.5} fill="var(--fc-text-muted)" fontWeight={600}>
          HOP-1 CALLERS ({blast?.impacted_depth_1?.length ?? 0})
        </text>
        <text x={colX.direct} y={14} fontSize={9.5} fill="var(--fc-accent)" fontWeight={700}>
          MODIFIED ({blast?.direct_modules?.length ?? 0})
        </text>
        <text x={colX.target} y={14} fontSize={9.5} fill="var(--fc-text-muted)" fontWeight={600}>
          NEW DEPS ({addedEdges.length})
        </text>

        {/* Hop-2 -> Hop-1 connectors */}
        {hop2.map((m2, i) => {
          const y1 = yPos(i, hop2.length) + nodeH / 2;
          const targetIdx = Math.min(i, Math.max(hop1.length - 1, 0));
          if (hop1.length === 0) return null;
          const y2 = yPos(targetIdx, hop1.length) + nodeH / 2;
          return (
            <line
              key={`h2-${m2}`}
              x1={colX.hop2 + nodeW}
              y1={y1}
              x2={colX.hop1}
              y2={y2}
              stroke="var(--fc-border-strong)"
              strokeWidth={1.2}
              strokeDasharray="3 2"
            />
          );
        })}

        {/* Hop-1 -> Direct connectors */}
        {hop1.map((m1, i) => {
          const y1 = yPos(i, hop1.length) + nodeH / 2;
          const targetIdx = Math.min(i, Math.max(direct.length - 1, 0));
          if (direct.length === 0) return null;
          const y2 = yPos(targetIdx, direct.length) + nodeH / 2;
          return (
            <line
              key={`h1-${m1}`}
              x1={colX.hop1 + nodeW}
              y1={y1}
              x2={colX.direct}
              y2={y2}
              stroke="var(--fc-amber)"
              strokeWidth={1.4}
            />
          );
        })}

        {/* Direct -> New Dependency edges (dashed crimson on drift!) */}
        {addedEdges.map((edge) => {
          const srcIdx = Math.max(direct.indexOf(edge.source), 0);
          const dstIdx = Math.max(targets.indexOf(edge.target), 0);
          const y1 = yPos(srcIdx, Math.max(direct.length, 1)) + nodeH / 2;
          const y2 = yPos(dstIdx, Math.max(targets.length, 1)) + nodeH / 2;
          const isDrift = Boolean(edge.is_architecture_drift);
          return (
            <line
              key={`dep-${edge.source}-${edge.target}`}
              x1={colX.direct + nodeW}
              y1={y1}
              x2={colX.target}
              y2={y2}
              stroke={isDrift ? "var(--fc-rose)" : "var(--fc-emerald)"}
              strokeWidth={isDrift ? 2 : 1.4}
              strokeDasharray={isDrift ? "5 3" : undefined}
            />
          );
        })}

        {/* Hop-2 Nodes */}
        {hop2.map((mod, idx) => {
          const y = yPos(idx, hop2.length);
          return (
            <g key={`n2-${mod}`}>
              <rect
                x={colX.hop2}
                y={y}
                width={nodeW}
                height={nodeH}
                rx={5}
                fill="var(--fc-surface-recessed)"
                stroke="var(--fc-border-strong)"
              />
              <text x={colX.hop2 + 6} y={y + 14} fontSize={9.5} fill="var(--fc-text-secondary)">
                {compactModuleLabel(mod)}
              </text>
            </g>
          );
        })}

        {/* Hop-1 Nodes */}
        {hop1.map((mod, idx) => {
          const y = yPos(idx, hop1.length);
          return (
            <g key={`n1-${mod}`}>
              <rect
                x={colX.hop1}
                y={y}
                width={nodeW}
                height={nodeH}
                rx={5}
                fill="var(--fc-surface-recessed)"
                stroke="var(--fc-amber)"
              />
              <text x={colX.hop1 + 6} y={y + 14} fontSize={9.5} fill="var(--fc-text)">
                {compactModuleLabel(mod)}
              </text>
            </g>
          );
        })}

        {/* Direct Modified Nodes */}
        {direct.map((mod, idx) => {
          const y = yPos(idx, direct.length);
          return (
            <g key={`nd-${mod}`}>
              <rect
                x={colX.direct}
                y={y}
                width={nodeW}
                height={nodeH}
                rx={5}
                fill="var(--fc-accent-soft)"
                stroke="var(--fc-accent)"
                strokeWidth={1.5}
              />
              <text x={colX.direct + 6} y={y + 14} fontSize={9.5} fontWeight={600} fill="var(--fc-text)">
                {compactModuleLabel(mod)}
              </text>
            </g>
          );
        })}

        {/* New Target Dependency Nodes */}
        {targets.map((mod, idx) => {
          const y = yPos(idx, targets.length);
          const hasDrift = addedEdges.some(
            (e) => e.target === mod && e.is_architecture_drift,
          );
          return (
            <g key={`nt-${mod}`}>
              <rect
                x={colX.target}
                y={y}
                width={nodeW}
                height={nodeH}
                rx={5}
                fill="var(--fc-surface-recessed)"
                stroke={hasDrift ? "var(--fc-rose)" : "var(--fc-emerald)"}
                strokeDasharray={hasDrift ? "4 2" : undefined}
              />
              <text
                x={colX.target + 6}
                y={y + 14}
                fontSize={9.5}
                fill={hasDrift ? "var(--fc-rose)" : "var(--fc-text)"}
              >
                {compactModuleLabel(mod)}
              </text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}

export function ChangedFilesPanel({
  changedFiles,
  diffStats,
  findings,
  structuralDiff = null,
}: ChangedFilesPanelProps) {
  const findingCountsByPath = useMemo(() => {
    const counts = new Map<string, { total: number; blocking: number }>();
    for (const f of findings) {
      if (!f.file_path) continue;
      const cur = counts.get(f.file_path) ?? { total: 0, blocking: 0 };
      cur.total += 1;
      if (
        (f.severity === "blocker" || f.severity === "major") &&
        (f.disposition ?? "active") === "active"
      ) {
        cur.blocking += 1;
      }
      counts.set(f.file_path, cur);
    }
    return counts;
  }, [findings]);

  const groupedByLayer = useMemo(() => {
    const entries: NormalizedFileEntry[] =
      diffStats.length > 0
        ? diffStats.map((s) => ({
            path: s.path,
            layer: s.layer ?? inferLayerFallback(s.path),
            additions: s.additions ?? 0,
            deletions: s.deletions ?? 0,
            status: s.status ?? "modified",
            isProtected: Boolean(s.is_protected),
            outsideAllowed: Boolean(s.outside_allowed),
            hasLineStats: (s.additions ?? 0) > 0 || (s.deletions ?? 0) > 0,
          }))
        : changedFiles.map((filePath) => ({
            path: filePath,
            layer: inferLayerFallback(filePath),
            additions: 0,
            deletions: 0,
            status: "modified",
            isProtected: false,
            outsideAllowed: false,
            hasLineStats: false,
          }));

    const groups = new Map<string, NormalizedFileEntry[]>();
    for (const entry of entries) {
      const list = groups.get(entry.layer) ?? [];
      list.push(entry);
      groups.set(entry.layer, list);
    }
    return Array.from(groups.entries()).sort(([a], [b]) => a.localeCompare(b));
  }, [changedFiles, diffStats]);

  const hasStructuralImpact = Boolean(
    structuralDiff &&
      ((structuralDiff.blast_radius?.direct_modules?.length ?? 0) > 0 ||
        (structuralDiff.symbol_changes?.length ?? 0) > 0 ||
        (structuralDiff.dependency_changes?.length ?? 0) > 0),
  );

  if (groupedByLayer.length === 0 && !hasStructuralImpact) {
    return (
      <div className="p-4" data-testid="changed-files-panel">
        <div className="py-6 text-center text-xs text-[var(--fc-text-muted)]">
          No changed files recorded for this run yet.
        </div>
      </div>
    );
  }

  const blast = structuralDiff?.blast_radius;
  const blastRisk = blast?.risk_level ?? "low";
  const blastRiskClass =
    blastRisk === "high"
      ? "fc-pill fc-pill-rose"
      : blastRisk === "medium"
        ? "fc-pill fc-pill-amber"
        : "fc-pill fc-pill-emerald";
  const symbolChanges = structuralDiff?.symbol_changes ?? [];
  const driftEdges = (structuralDiff?.dependency_changes ?? []).filter(
    (edge) => edge.change_type === "added" && edge.is_architecture_drift,
  );

  return (
    <div className="space-y-3 p-4" data-testid="changed-files-panel">
      {hasStructuralImpact && structuralDiff && (
        <section
          data-testid="structural-diff-panel"
          className="space-y-3 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-3"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <Network className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
              <span className="text-xs font-semibold text-[var(--fc-text)]">
                Blast Radius &amp; Structural Impact
              </span>
              <span className={`${blastRiskClass} fc-mono !text-[10.5px]`}>
                {blastRisk.toUpperCase()} BLAST
              </span>
              {(blast?.architecture_drift_edges ?? 0) > 0 && (
                <span className="fc-pill fc-pill-rose fc-mono !text-[10.5px]">
                  <AlertTriangle className="h-3 w-3" />
                  {blast?.architecture_drift_edges} Drift Edge(s)
                </span>
              )}
            </div>
            <div className="fc-mono flex flex-wrap items-center gap-2 text-[11px] text-[var(--fc-text-muted)]">
              <span>{blast?.direct_modules?.length ?? 0} direct</span>
              <span>·</span>
              <span>
                {blast?.impacted_upstream_modules?.length ?? 0} upstream (2-hop)
              </span>
              <span>·</span>
              <span>{blast?.public_signature_changes ?? 0} sig change(s)</span>
            </div>
          </div>

          <BlastRadiusTopologySvg structuralDiff={structuralDiff} />

          {driftEdges.length > 0 && (
            <div className="rounded border border-[var(--fc-rose)]/40 bg-[var(--fc-rose-soft)] px-2.5 py-1.5 text-[11px] text-[var(--fc-rose)]">
              <span className="font-semibold">Architecture drift edges: </span>
              {driftEdges.map((edge) => `${edge.source} → ${edge.target}`).join(", ")}
            </div>
          )}

          {symbolChanges.length > 0 && (
            <div
              data-testid="symbol-changes-table"
              className="overflow-x-auto rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)]"
            >
              <div className="fc-hairline-b flex items-center gap-1.5 px-2.5 py-1.5 text-[11px] font-medium text-[var(--fc-text-secondary)]">
                <GitBranch className="h-3 w-3 text-[var(--fc-accent)]" />
                Symbol Changes ({symbolChanges.length})
              </div>
              <table className="w-full border-collapse text-left text-[11px]">
                <thead>
                  <tr className="fc-hairline-b text-[10px] uppercase text-[var(--fc-text-muted)]">
                    <th className="px-2.5 py-1.5 font-medium">Change</th>
                    <th className="px-2.5 py-1.5 font-medium">Symbol</th>
                    <th className="px-2.5 py-1.5 font-medium">Kind</th>
                    <th className="px-2.5 py-1.5 font-medium">File</th>
                    <th className="px-2.5 py-1.5 font-medium">Contract</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--fc-border)]">
                  {symbolChanges.slice(0, 20).map((sym) => (
                    <tr
                      key={`${sym.file_path}:${sym.symbol_name}:${sym.change_type}`}
                    >
                      <td className="px-2.5 py-1.5">
                        <span
                          className={
                            SYMBOL_CHANGE_STYLE[sym.change_type] ??
                            "fc-pill fc-pill-neutral fc-mono !text-[10px]"
                          }
                        >
                          {sym.change_type}
                        </span>
                      </td>
                      <td className="fc-mono px-2.5 py-1.5 font-medium text-[var(--fc-text)]">
                        {sym.symbol_name}
                      </td>
                      <td className="fc-mono px-2.5 py-1.5 text-[var(--fc-text-muted)]">
                        {sym.symbol_kind}
                      </td>
                      <td className="fc-mono px-2.5 py-1.5 text-[var(--fc-text-secondary)]">
                        {sym.file_path}
                      </td>
                      <td className="px-2.5 py-1.5">
                        {sym.signature_changed ? (
                          <span className="fc-pill fc-pill-amber !text-[10px]">
                            Signature Changed
                          </span>
                        ) : (
                          <span className="text-[10.5px] text-[var(--fc-text-muted)]">
                            Internal
                          </span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {groupedByLayer.map(([layer, entries]) => {
        const layerAdd = entries.reduce((sum, e) => sum + e.additions, 0);
        const layerDel = entries.reduce((sum, e) => sum + e.deletions, 0);
        return (
          <div
            key={layer}
            className="overflow-hidden rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)]"
          >
            <div className="fc-hairline-b flex flex-wrap items-center justify-between gap-2 bg-[var(--fc-surface)] px-3 py-1.5 text-[11px]">
              <div className="flex items-center gap-2">
                <span className="fc-pill fc-pill-neutral fc-mono !text-[10.5px]">
                  {layer}
                </span>
                <span className="text-[var(--fc-text-muted)]">
                  {entries.length} file{entries.length === 1 ? "" : "s"}
                </span>
              </div>
              {(layerAdd > 0 || layerDel > 0) && (
                <span className="fc-mono text-[11px]">
                  <span className="text-[var(--fc-emerald)]">+{layerAdd}</span>{" "}
                  <span className="text-[var(--fc-rose)]">-{layerDel}</span>
                </span>
              )}
            </div>

            <ul className="m-0 list-none divide-y divide-[var(--fc-border)] p-0">
              {entries.map((entry) => {
                const statusMeta =
                  STATUS_BADGE[entry.status] ?? STATUS_BADGE.modified;
                const fCounts = findingCountsByPath.get(entry.path);
                const churn = entry.additions + entry.deletions;
                const addPct =
                  churn > 0 ? Math.round((entry.additions / churn) * 100) : 0;

                return (
                  <li
                    key={entry.path}
                    className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs"
                  >
                    <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
                      <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[var(--fc-accent)]" />
                      <span className={statusMeta.className}>
                        {statusMeta.label}
                      </span>
                      <code className="fc-mono break-all text-[var(--fc-text)]">
                        {entry.path}
                      </code>
                      {entry.outsideAllowed && (
                        <span className="fc-pill fc-pill-rose !text-[10px]">
                          <AlertTriangle className="h-2.5 w-2.5" />
                          Outside Scope
                        </span>
                      )}
                      {entry.isProtected && (
                        <span className="fc-pill fc-pill-amber !text-[10px]">
                          <ShieldAlert className="h-2.5 w-2.5" />
                          Protected
                        </span>
                      )}
                    </div>

                    <div className="flex shrink-0 items-center gap-2">
                      {fCounts && fCounts.total > 0 && (
                        <span
                          className={`fc-pill fc-mono !text-[10px] ${
                            fCounts.blocking > 0
                              ? "fc-pill-rose"
                              : "fc-pill-neutral"
                          }`}
                        >
                          {fCounts.total} finding{fCounts.total === 1 ? "" : "s"}
                        </span>
                      )}
                      {entry.hasLineStats && (
                        <div className="fc-mono flex items-center gap-1.5 text-[11px]">
                          <span className="text-[var(--fc-emerald)]">
                            +{entry.additions}
                          </span>
                          <span className="text-[var(--fc-rose)]">
                            -{entry.deletions}
                          </span>
                          <span className="inline-flex h-1.5 w-12 overflow-hidden rounded-full bg-[var(--fc-border)]">
                            <span
                              style={{
                                width: `${addPct}%`,
                                backgroundColor: "var(--fc-emerald)",
                              }}
                            />
                            <span
                              style={{
                                width: `${100 - addPct}%`,
                                backgroundColor: "var(--fc-rose)",
                              }}
                            />
                          </span>
                        </div>
                      )}
                    </div>
                  </li>
                );
              })}
            </ul>
          </div>
        );
      })}
    </div>
  );
}
