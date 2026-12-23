import { AlertTriangle, FileCode2, ShieldAlert } from "lucide-react";
import { useMemo } from "react";
import type { FileDiffStat, ReviewFinding } from "../api/client";

interface ChangedFilesPanelProps {
  changedFiles: string[];
  diffStats: FileDiffStat[];
  findings: ReviewFinding[];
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

function inferLayerFallback(path: string): string {
  const parts = path.replace(/^\.\//, "").split("/");
  if (parts[0] === "forgecruise" && parts.length > 2) return parts[1];
  if (parts[0] === "web") return "web";
  if (parts[0] === "tests") return "tests";
  if (parts[0] === "docs") return "docs";
  return parts.length > 1 ? parts[0] : "root";
}

export function ChangedFilesPanel({
  changedFiles,
  diffStats,
  findings,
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

  if (groupedByLayer.length === 0) {
    return (
      <div className="p-4" data-testid="changed-files-panel">
        <div className="py-6 text-center text-xs text-[var(--fc-text-muted)]">
          No changed files recorded for this run yet.
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-3 p-4" data-testid="changed-files-panel">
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
                const addPct = churn > 0 ? Math.round((entry.additions / churn) * 100) : 0;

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
                        <div className="flex items-center gap-1.5 fc-mono text-[11px]">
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
