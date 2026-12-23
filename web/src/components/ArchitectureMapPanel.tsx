import {
  AlertTriangle,
  ArrowDownLeft,
  ArrowUpRight,
  Code2,
  Layers,
  RefreshCw,
  Search,
  ShieldCheck,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  apiClient,
  type ArchitectureModuleNode,
  type ArchitectureSnapshot,
} from "../api/client";

interface ArchitectureMapPanelProps {
  activeProject?: string | null;
}

const HEALTH_DOT: Record<string, string> = {
  healthy: "bg-[var(--fc-emerald)]",
  watch: "bg-[var(--fc-amber)]",
  hotspot: "bg-[var(--fc-rose)]",
};

const HEALTH_PILL: Record<string, string> = {
  healthy: "fc-pill fc-pill-emerald",
  watch: "fc-pill fc-pill-amber",
  hotspot: "fc-pill fc-pill-rose",
};

function shortModuleName(moduleId: string): string {
  return moduleId.replace(/^forgecruise\./, "");
}

export function ArchitectureMapPanel({
  activeProject = null,
}: ArchitectureMapPanelProps) {
  const [snapshot, setSnapshot] = useState<ArchitectureSnapshot | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedLayer, setSelectedLayer] = useState<string>("all");
  const [query, setQuery] = useState<string>("");
  const [selectedModuleId, setSelectedModuleId] = useState<string | null>(null);

  const loadSnapshot = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await apiClient.getArchitecture({
        project: activeProject ?? undefined,
      });
      setSnapshot(data);
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Failed to load architecture map",
      );
    } finally {
      setLoading(false);
    }
  }, [activeProject]);

  useEffect(() => {
    void loadSnapshot();
  }, [loadSnapshot]);

  const moduleById = useMemo(() => {
    const map = new Map<string, ArchitectureModuleNode>();
    for (const mod of snapshot?.modules ?? []) {
      map.set(mod.module_id, mod);
    }
    return map;
  }, [snapshot]);

  const violationModules = useMemo(() => {
    const set = new Set<string>();
    for (const edge of snapshot?.edges ?? []) {
      if (edge.is_violation) {
        set.add(edge.source);
        set.add(edge.target);
      }
    }
    return set;
  }, [snapshot]);

  const filteredModules = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return (snapshot?.modules ?? []).filter((mod) => {
      if (selectedLayer !== "all" && mod.layer !== selectedLayer) {
        return false;
      }
      if (!needle) return true;
      return (
        mod.module_id.toLowerCase().includes(needle) ||
        mod.file_path.toLowerCase().includes(needle) ||
        (mod.summary ?? "").toLowerCase().includes(needle) ||
        (mod.symbols ?? []).some((sym) => sym.toLowerCase().includes(needle))
      );
    });
  }, [snapshot, selectedLayer, query]);

  const modulesByLayer = useMemo(() => {
    const grouped = new Map<string, ArchitectureModuleNode[]>();
    for (const mod of filteredModules) {
      const list = grouped.get(mod.layer) ?? [];
      list.push(mod);
      grouped.set(mod.layer, list);
    }
    const order = (snapshot?.layers ?? []).map((layer) => layer.layer);
    return Array.from(grouped.entries()).sort(([a], [b]) => {
      const ia = order.indexOf(a);
      const ib = order.indexOf(b);
      if (ia !== -1 && ib !== -1) return ia - ib;
      return a.localeCompare(b);
    });
  }, [filteredModules, snapshot]);

  const layerLabelByKey = useMemo(() => {
    const map = new Map<string, string>();
    for (const layer of snapshot?.layers ?? []) {
      map.set(layer.layer, layer.label);
    }
    return map;
  }, [snapshot]);

  const selectedModule = selectedModuleId
    ? (moduleById.get(selectedModuleId) ?? null)
    : null;
  const selectedUpstreamSet = useMemo(
    () => new Set(selectedModule?.imported_by ?? []),
    [selectedModule],
  );
  const selectedDownstreamSet = useMemo(
    () => new Set(selectedModule?.imports ?? []),
    [selectedModule],
  );
  const selectedViolations = useMemo(() => {
    if (!selectedModule) return [];
    return (snapshot?.edges ?? []).filter(
      (edge) =>
        edge.is_violation &&
        (edge.source === selectedModule.module_id ||
          edge.target === selectedModule.module_id),
    );
  }, [snapshot, selectedModule]);

  if (loading && !snapshot) {
    return (
      <div
        data-testid="architecture-map-panel"
        className="fc-panel p-8 text-center text-xs text-[var(--fc-text-muted)]"
      >
        Scanning live repository AST architecture map...
      </div>
    );
  }

  if (error) {
    return (
      <div
        data-testid="architecture-map-panel"
        className="fc-panel space-y-2 p-6 text-center text-xs text-[var(--fc-rose)]"
      >
        <div>{error}</div>
        <button
          type="button"
          className="fc-btn fc-btn-secondary"
          onClick={() => void loadSnapshot()}
        >
          <RefreshCw className="h-3.5 w-3.5" />
          Retry
        </button>
      </div>
    );
  }

  if (!snapshot || snapshot.total_modules === 0) {
    return (
      <div
        data-testid="architecture-map-panel"
        className="fc-panel p-8 text-center text-xs text-[var(--fc-text-muted)]"
      >
        No local source modules detected for this project checkout yet.
      </div>
    );
  }

  const hotspotCount = (snapshot.modules ?? []).filter(
    (mod) => mod.health === "hotspot",
  ).length;

  return (
    <div data-testid="architecture-map-panel" className="space-y-4">
      {/* Macro KPI Summary */}
      <section className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
        <div className="fc-panel p-3">
          <div className="text-[11px] text-[var(--fc-text-muted)]">Modules</div>
          <div className="fc-mono mt-1 text-xl font-semibold">
            {snapshot.total_modules}
          </div>
          <div className="text-[10.5px] text-[var(--fc-text-muted)]">
            {snapshot.layers?.length ?? 0} architectural layers
          </div>
        </div>
        <div className="fc-panel p-3">
          <div className="text-[11px] text-[var(--fc-text-muted)]">
            Total Source LOC
          </div>
          <div className="fc-mono mt-1 text-xl font-semibold">
            {(snapshot.total_loc ?? 0).toLocaleString()}
          </div>
          <div className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
            HEAD {snapshot.head_sha ? snapshot.head_sha.slice(0, 8) : "working"}
          </div>
        </div>
        <div className="fc-panel p-3">
          <div className="text-[11px] text-[var(--fc-text-muted)]">
            Dependency Edges
          </div>
          <div className="fc-mono mt-1 text-xl font-semibold">
            {snapshot.edges?.length ?? 0}
          </div>
          <div className="text-[10.5px] text-[var(--fc-text-muted)]">
            AST-verified internal links
          </div>
        </div>
        <div className="fc-panel p-3">
          <div className="text-[11px] text-[var(--fc-text-muted)]">Hotspots</div>
          <div className="fc-mono mt-1 text-xl font-semibold text-[var(--fc-amber)]">
            {hotspotCount}
          </div>
          <div className="text-[10.5px] text-[var(--fc-text-muted)]">
            &gt;950 Py / &gt;850 TS LOC
          </div>
        </div>
        <div className="fc-panel p-3">
          <div className="text-[11px] text-[var(--fc-text-muted)]">
            Layer Violations
          </div>
          <div className="mt-1 flex items-center gap-1.5">
            {(snapshot.violation_count ?? 0) === 0 ? (
              <>
                <ShieldCheck className="h-4 w-4 text-[var(--fc-emerald)]" />
                <span className="fc-mono text-xl font-semibold text-[var(--fc-emerald)]">
                  0
                </span>
              </>
            ) : (
              <>
                <AlertTriangle className="h-4 w-4 text-[var(--fc-rose)]" />
                <span className="fc-mono text-xl font-semibold text-[var(--fc-rose)]">
                  {snapshot.violation_count}
                </span>
              </>
            )}
          </div>
          <div className="text-[10.5px] text-[var(--fc-text-muted)]">
            L0–L4 DAG &amp; isolation guard
          </div>
        </div>
      </section>

      {/* Filter & Search Toolbar */}
      <div className="fc-panel flex flex-wrap items-center justify-between gap-2.5 p-3">
        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            className={`fc-pill cursor-pointer transition ${
              selectedLayer === "all" ? "fc-pill-blue" : "fc-pill-neutral"
            }`}
            onClick={() => setSelectedLayer("all")}
          >
            All Layers ({snapshot.total_modules})
          </button>
          {(snapshot.layers ?? []).map((layer) => (
            <button
              key={layer.layer}
              type="button"
              className={`fc-pill cursor-pointer transition ${
                selectedLayer === layer.layer ? "fc-pill-blue" : "fc-pill-neutral"
              }`}
              onClick={() => setSelectedLayer(layer.layer)}
            >
              {layer.label} ({layer.module_count})
            </button>
          ))}
        </div>

        <div className="flex items-center gap-2">
          <label className="relative block">
            <Search className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-[var(--fc-text-muted)]" />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search module, file, or symbol..."
              aria-label="Search architecture modules"
              className="fc-input w-56 !pl-8 !text-xs"
            />
          </label>
          <button
            type="button"
            className="fc-btn fc-btn-secondary !px-2.5 !py-1.5"
            onClick={() => void loadSnapshot()}
            title="Refresh architecture map"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>
        </div>
      </div>

      {/* Macro Swimlanes + Micro Inspector */}
      <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_340px]">
        <div className="space-y-3">
          {modulesByLayer.map(([layerKey, mods]) => (
            <section
              key={layerKey}
              data-testid={`arch-layer-${layerKey}`}
              className="fc-panel overflow-hidden"
            >
              <header className="fc-hairline-b flex items-center justify-between bg-[var(--fc-surface-recessed)] px-3.5 py-2">
                <div className="flex items-center gap-2">
                  <Layers className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
                  <span className="text-xs font-semibold">
                    {layerLabelByKey.get(layerKey) ?? layerKey}
                  </span>
                </div>
                <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                  {mods.length} module{mods.length === 1 ? "" : "s"} ·{" "}
                  {mods.reduce((s, m) => s + (m.loc ?? 0), 0).toLocaleString()} LOC
                </span>
              </header>

              <div className="grid gap-2 p-3 sm:grid-cols-2 xl:grid-cols-3">
                {mods.map((mod) => {
                  const isSelected = selectedModuleId === mod.module_id;
                  const isUpstream = selectedUpstreamSet.has(mod.module_id);
                  const isDownstream = selectedDownstreamSet.has(mod.module_id);
                  const hasViolation = violationModules.has(mod.module_id);
                  const dimmed =
                    selectedModule !== null &&
                    !isSelected &&
                    !isUpstream &&
                    !isDownstream;

                  let ringClass = "border-[var(--fc-border)] hover:border-[var(--fc-border-strong)]";
                  if (isSelected) {
                    ringClass = "border-[var(--fc-accent)] ring-1 ring-[var(--fc-accent)] bg-[var(--fc-accent-soft)]";
                  } else if (isUpstream) {
                    ringClass = "border-[var(--fc-amber)] bg-[var(--fc-amber-soft)]";
                  } else if (isDownstream) {
                    ringClass = "border-[var(--fc-emerald)] bg-[var(--fc-emerald-soft)]";
                  }

                  return (
                    <button
                      key={mod.module_id}
                      type="button"
                      data-testid={`arch-node-${mod.module_id}`}
                      onClick={() =>
                        setSelectedModuleId(isSelected ? null : mod.module_id)
                      }
                      className={`cursor-pointer rounded-md border p-2.5 text-left transition ${ringClass} ${
                        dimmed ? "opacity-45" : ""
                      }`}
                    >
                      <div className="flex items-center justify-between gap-1.5">
                        <span className="fc-mono truncate text-[11.5px] font-semibold text-[var(--fc-text)]">
                          {shortModuleName(mod.module_id)}
                        </span>
                        <span className="flex shrink-0 items-center gap-1">
                          {hasViolation && (
                            <AlertTriangle className="h-3 w-3 text-[var(--fc-rose)]" />
                          )}
                          <span
                            className={`h-2 w-2 rounded-full ${
                              HEALTH_DOT[mod.health ?? "healthy"] ??
                              HEALTH_DOT.healthy
                            }`}
                            title={`Health: ${mod.health ?? "healthy"}`}
                          />
                        </span>
                      </div>

                      {mod.summary && (
                        <p className="mt-1 line-clamp-2 text-[10.5px] text-[var(--fc-text-muted)]">
                          {mod.summary}
                        </p>
                      )}

                      <div className="fc-mono mt-2 flex flex-wrap items-center justify-between gap-1 text-[10px] text-[var(--fc-text-secondary)]">
                        <span>{mod.loc ?? 0} LOC</span>
                        <span>
                          ←{mod.imported_by?.length ?? 0} · →
                          {mod.imports?.length ?? 0}
                        </span>
                      </div>
                    </button>
                  );
                })}
              </div>
            </section>
          ))}
        </div>

        {/* Micro Drill-Down Inspector */}
        <aside
          data-testid="arch-module-inspector"
          className="fc-panel h-fit space-y-3 p-3.5 lg:sticky lg:top-4"
        >
          {!selectedModule ? (
            <div className="space-y-2 py-6 text-center text-xs text-[var(--fc-text-muted)]">
              <Code2 className="mx-auto h-5 w-5 opacity-60" />
              <div className="font-medium text-[var(--fc-text-secondary)]">
                Select any module to inspect dependencies
              </div>
              <p className="text-[11px]">
                Click a node to highlight its direct upstream callers (amber) and
                downstream dependencies (emerald).
              </p>
            </div>
          ) : (
            <>
              <div className="space-y-1">
                <div className="flex items-start justify-between gap-2">
                  <div className="fc-mono break-all text-xs font-semibold text-[var(--fc-text)]">
                    {selectedModule.module_id}
                  </div>
                  <span
                    className={`${
                      HEALTH_PILL[selectedModule.health ?? "healthy"] ??
                      HEALTH_PILL.healthy
                    } shrink-0 !text-[10px]`}
                  >
                    {selectedModule.health ?? "healthy"}
                  </span>
                </div>
                <div className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                  {selectedModule.file_path} · {selectedModule.loc ?? 0} LOC
                </div>
                {selectedModule.summary && (
                  <p className="pt-1 text-xs text-[var(--fc-text-secondary)]">
                    {selectedModule.summary}
                  </p>
                )}
              </div>

              {selectedViolations.length > 0 && (
                <div className="rounded border border-[var(--fc-rose)]/40 bg-[var(--fc-rose-soft)] p-2 text-[11px] text-[var(--fc-rose)]">
                  <div className="font-semibold">Layer Violations</div>
                  <ul className="mt-1 list-disc pl-4">
                    {selectedViolations.map((edge) => (
                      <li key={`${edge.source}-${edge.target}`}>
                        {edge.violation_reason ||
                          `${edge.source} -> ${edge.target}`}
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              <div className="space-y-1.5">
                <div className="flex items-center gap-1.5 text-[11px] font-semibold text-[var(--fc-amber)]">
                  <ArrowUpRight className="h-3.5 w-3.5" />
                  Upstream Callers ({selectedModule.imported_by?.length ?? 0})
                </div>
                {(selectedModule.imported_by?.length ?? 0) === 0 ? (
                  <div className="text-[11px] text-[var(--fc-text-muted)]">
                    Entrypoint / leaf module (no internal callers).
                  </div>
                ) : (
                  <div className="flex flex-wrap gap-1">
                    {(selectedModule.imported_by ?? []).map((caller) => (
                      <button
                        key={caller}
                        type="button"
                        onClick={() => setSelectedModuleId(caller)}
                        className="fc-pill fc-pill-amber fc-mono cursor-pointer !text-[10px]"
                      >
                        {shortModuleName(caller)}
                      </button>
                    ))}
                  </div>
                )}
              </div>

              <div className="space-y-1.5">
                <div className="flex items-center gap-1.5 text-[11px] font-semibold text-[var(--fc-emerald)]">
                  <ArrowDownLeft className="h-3.5 w-3.5" />
                  Downstream Dependencies ({selectedModule.imports?.length ?? 0})
                </div>
                {(selectedModule.imports?.length ?? 0) === 0 ? (
                  <div className="text-[11px] text-[var(--fc-text-muted)]">
                    Zero internal module dependencies (pure foundation).
                  </div>
                ) : (
                  <div className="flex flex-wrap gap-1">
                    {(selectedModule.imports ?? []).map((dep) => (
                      <button
                        key={dep}
                        type="button"
                        onClick={() => setSelectedModuleId(dep)}
                        className="fc-pill fc-pill-emerald fc-mono cursor-pointer !text-[10px]"
                      >
                        {shortModuleName(dep)}
                      </button>
                    ))}
                  </div>
                )}
              </div>

              {(selectedModule.symbols?.length ?? 0) > 0 && (
                <div className="space-y-1.5">
                  <div className="text-[11px] font-semibold text-[var(--fc-text-secondary)]">
                    Public Symbols ({selectedModule.symbols?.length ?? 0})
                  </div>
                  <div className="flex flex-wrap gap-1">
                    {(selectedModule.symbols ?? []).map((sym) => (
                      <span
                        key={sym}
                        className="fc-pill fc-pill-neutral fc-mono !text-[10px]"
                      >
                        {sym}
                      </span>
                    ))}
                  </div>
                </div>
              )}
            </>
          )}
        </aside>
      </div>
    </div>
  );
}
