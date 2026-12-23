import {
  Activity,
  BookOpen,
  ChevronDown,
  ChevronRight,
  FolderGit2,
  Layers,
  Lightbulb,
  Play,
  Search,
  ShieldCheck,
  User,
} from "lucide-react";
import { useMemo, useState } from "react";
import type { FailureCluster, HarnessSnapshot, Lesson } from "../api/client";
import { ArchitectureMapPanel } from "../components/ArchitectureMapPanel";
import { CopyCommand } from "../components/CopyCommand";
import { StatusBadge } from "../components/StatusBadge";
import { formatDurationMs } from "../utils/format";

interface HarnessViewProps {
  harness: HarnessSnapshot | null;
  activeProject?: string | null;
  activeOwner?: string | null;
  onSelectSpec: (specId: string) => void;
  onOpenRun?: (runId: string, projectId?: string | null) => void;
}

type SuggestionScope = "unresolved" | "all";
type HarnessSubView = "diagnostics" | "architecture";

function formatPct(rate: number | undefined): string {
  return `${Math.round((rate ?? 0) * 100)}%`;
}

function summarizeClusterTitle(
  cluster: Pick<FailureCluster, "sample_title" | "sample_reason" | "cluster_key">,
  maxLen = 110,
): string {
  const explicit = cluster.sample_title?.trim();
  if (explicit) return explicit;
  const raw = cluster.sample_reason ?? "";
  const firstLine =
    raw
      .split(/\r?\n/)
      .map((line) => line.trim())
      .find((line) => line.length > 0) ?? "";
  if (!firstLine) return cluster.cluster_key;
  const firstSentence = firstLine.split(/(?<=[.!?])\s+/)[0]?.trim() ?? firstLine;
  const normalized = firstSentence.replace(/\s+/g, " ");
  if (normalized.length <= maxLen) return normalized;
  return `${normalized.slice(0, maxLen - 3).trimEnd()}...`;
}

function matchesLessonQuery(lesson: Lesson, rawQuery: string): boolean {
  const query = rawQuery.trim().toLowerCase();
  if (!query) return true;
  const fields = [
    lesson.id,
    lesson.title,
    lesson.cue,
    lesson.guidance,
    ...(lesson.path_globs ?? []),
  ];
  return fields.some((value) => value.toLowerCase().includes(query));
}

export function HarnessView({
  harness,
  activeProject = null,
  activeOwner = null,
  onSelectSpec,
  onOpenRun,
}: HarnessViewProps) {
  const [subView, setSubView] = useState<HarnessSubView>("diagnostics");
  const [suggestionScope, setSuggestionScope] =
    useState<SuggestionScope>("unresolved");
  const [expandedClusters, setExpandedClusters] = useState<
    Record<string, boolean>
  >({});
  const [lessonFilter, setLessonFilter] = useState<string>("all");
  const [lessonQuery, setLessonQuery] = useState<string>("");

  const suggestions = harness?.suggestions ?? [];
  const unresolvedSuggestions = useMemo(
    () => suggestions.filter((sug) => !sug.resolved),
    [suggestions],
  );
  const visibleSuggestions = useMemo(
    () =>
      suggestionScope === "unresolved" ? unresolvedSuggestions : suggestions,
    [suggestionScope, unresolvedSuggestions, suggestions],
  );

  const lessons = harness?.lessons ?? [];
  const filteredLessons = useMemo(() => {
    return lessons.filter((item) => {
      if (lessonFilter !== "all" && item.status !== lessonFilter) {
        return false;
      }
      return matchesLessonQuery(item, lessonQuery);
    });
  }, [lessons, lessonFilter, lessonQuery]);

  if (!harness) {
    return (
      <div className="fc-panel p-8 text-center text-xs text-[var(--fc-text-muted)]">
        Loading Harness telemetry and diagnostics...
      </div>
    );
  }

  const t = harness.telemetry;
  const clusters = harness.clusters ?? [];

  const totalRuns = Math.max(t.total_runs ?? 0, 1);
  const mergedRuns = t.merged_runs ?? 0;
  const activeRuns = t.active_runs ?? 0;
  const pausedRuns = t.needs_human_runs ?? 0;
  const abortedRuns = t.aborted_runs ?? 0;

  const mergedPct = Math.min((mergedRuns / totalRuns) * 100, 100);
  const activePct = Math.min((activeRuns / totalRuns) * 100, 100);
  const pausedPct = Math.min((pausedRuns / totalRuns) * 100, 100);
  const abortedPct = Math.min((abortedRuns / totalRuns) * 100, 100);

  const firstPassPct = Math.round((t.first_pass_review_rate ?? 0) * 100);
  const humanPct = Math.round((t.human_intervention_rate ?? 0) * 100);
  const autofixPct = Math.min(((t.avg_autofix_rounds ?? 0) / 2) * 100, 100);
  const refutedCount = t.findings_refuted_count ?? 0;
  const falsePositiveFilterPct = Math.round(
    (t.false_positive_filter_rate ?? 0) * 100,
  );

  const maxLatencyMs = Math.max(
    t.coding_latency?.p95_ms ?? 0,
    t.review_latency?.p95_ms ?? 0,
    t.autofix_latency?.p95_ms ?? 0,
    t.verify_latency?.p95_ms ?? 0,
    1,
  );

  const latencyRows = [
    {
      label: "coding",
      p50: t.coding_latency?.p50_ms ?? 0,
      p95: t.coding_latency?.p95_ms ?? 0,
      color: "var(--fc-accent)",
    },
    {
      label: "review",
      p50: t.review_latency?.p50_ms ?? 0,
      p95: t.review_latency?.p95_ms ?? 0,
      color: "var(--fc-emerald)",
    },
    {
      label: "autofix",
      p50: t.autofix_latency?.p50_ms ?? 0,
      p95: t.autofix_latency?.p95_ms ?? 0,
      color: "var(--fc-amber)",
    },
    {
      label: "verify",
      p50: t.verify_latency?.p50_ms ?? 0,
      p95: t.verify_latency?.p95_ms ?? 0,
      color: "var(--fc-blue)",
    },
  ];

  const toggleCluster = (key: string) => {
    setExpandedClusters((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div
          role="tablist"
          aria-label="Harness sections"
          className="inline-flex rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface)] p-0.5 text-xs"
        >
          <button
            type="button"
            role="tab"
            aria-selected={subView === "diagnostics"}
            onClick={() => setSubView("diagnostics")}
            className={`inline-flex cursor-pointer items-center gap-1.5 rounded-md px-3 py-1.5 font-medium transition ${
              subView === "diagnostics"
                ? "bg-[var(--fc-accent)] text-white"
                : "text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
            }`}
          >
            <Activity className="h-3.5 w-3.5" />
            Diagnostics &amp; Lessons
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={subView === "architecture"}
            onClick={() => setSubView("architecture")}
            className={`inline-flex cursor-pointer items-center gap-1.5 rounded-md px-3 py-1.5 font-medium transition ${
              subView === "architecture"
                ? "bg-[var(--fc-accent)] text-white"
                : "text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
            }`}
          >
            <Layers className="h-3.5 w-3.5" />
            Architecture Map
          </button>
        </div>

        {(activeProject || activeOwner) && (
          <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--fc-text-secondary)]">
            <span>Active Harness scope:</span>
            {activeProject ? (
              <span className="fc-pill fc-pill-neutral fc-mono">
                <FolderGit2 className="h-3 w-3 opacity-70" />
                {activeProject}
              </span>
            ) : null}
            {activeOwner ? (
              <span className="fc-pill fc-pill-neutral fc-mono">
                <User className="h-3 w-3 opacity-70" />@{activeOwner}
              </span>
            ) : null}
          </div>
        )}
      </div>

      {subView === "architecture" ? (
        <ArchitectureMapPanel activeProject={activeProject} />
      ) : (
        <>
          {/* KPI Strip */}
      <section
        aria-label="Harness KPI strip"
        className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-6"
      >
        {/* Total Runs (4-state outcome breakdown) */}
        <div className="fc-panel flex flex-col justify-between gap-2 p-3.5">
          <div>
            <div className="text-[11px] font-medium text-[var(--fc-text-muted)]">
              Total Runs
            </div>
            <div className="fc-mono mt-1 text-2xl font-semibold tracking-tight">
              {t.total_runs ?? 0}
            </div>
          </div>
          <div className="space-y-1.5">
            <div className="fc-meter-track">
              {mergedRuns > 0 && (
                <div
                  title={`${mergedRuns} merged`}
                  style={{
                    width: `${mergedPct}%`,
                    backgroundColor: "var(--fc-emerald)",
                  }}
                />
              )}
              {activeRuns > 0 && (
                <div
                  title={`${activeRuns} active`}
                  style={{
                    width: `${activePct}%`,
                    backgroundColor: "var(--fc-blue)",
                  }}
                />
              )}
              {pausedRuns > 0 && (
                <div
                  title={`${pausedRuns} paused`}
                  style={{
                    width: `${pausedPct}%`,
                    backgroundColor: "var(--fc-amber)",
                  }}
                />
              )}
              {abortedRuns > 0 && (
                <div
                  title={`${abortedRuns} aborted`}
                  style={{
                    width: `${abortedPct}%`,
                    backgroundColor: "var(--fc-rose)",
                  }}
                />
              )}
            </div>
            <div className="text-[11px] text-[var(--fc-text-secondary)]">
              {mergedRuns} merged · {activeRuns} active · {pausedRuns} paused ·{" "}
              {abortedRuns} aborted
            </div>
          </div>
        </div>

        {/* First-Pass Review Rate */}
        <div className="fc-panel flex flex-col justify-between gap-2 p-3.5">
          <div>
            <div className="text-[11px] font-medium text-[var(--fc-text-muted)]">
              First-Pass Review Rate
            </div>
            <div className="fc-mono mt-1 text-2xl font-semibold tracking-tight text-[var(--fc-emerald)]">
              {formatPct(t.first_pass_review_rate)}
            </div>
          </div>
          <div className="space-y-1.5">
            <div className="fc-meter-track">
              <div
                style={{
                  width: `${firstPassPct}%`,
                  backgroundColor: "var(--fc-emerald)",
                }}
              />
            </div>
            <div className="text-[11px] text-[var(--fc-text-secondary)]">
              0 Blocker / 0 Major on round 0
            </div>
          </div>
        </div>

        {/* Avg Auto-Fix Rounds */}
        <div className="fc-panel flex flex-col justify-between gap-2 p-3.5">
          <div>
            <div className="text-[11px] font-medium text-[var(--fc-text-muted)]">
              Avg Auto-Fix Rounds
            </div>
            <div className="fc-mono mt-1 text-2xl font-semibold tracking-tight">
              {t.avg_autofix_rounds ?? 0}
            </div>
          </div>
          <div className="space-y-1.5">
            <div className="fc-meter-track">
              <div
                style={{
                  width: `${autofixPct}%`,
                  backgroundColor: "var(--fc-accent)",
                }}
              />
            </div>
            <div className="text-[11px] text-[var(--fc-text-secondary)]">
              Bounded circuit-breaker budget
            </div>
          </div>
        </div>

        {/* Human Intervention Rate */}
        <div className="fc-panel flex flex-col justify-between gap-2 p-3.5">
          <div>
            <div className="text-[11px] font-medium text-[var(--fc-text-muted)]">
              Human Intervention Rate
            </div>
            <div className="fc-mono mt-1 text-2xl font-semibold tracking-tight">
              {formatPct(t.human_intervention_rate)}
            </div>
          </div>
          <div className="space-y-1.5">
            <div className="fc-meter-track">
              <div
                style={{
                  width: `${humanPct}%`,
                  backgroundColor: "var(--fc-amber)",
                }}
              />
            </div>
            <div className="text-[11px] text-[var(--fc-text-secondary)]">
              High-leverage Needs You gates
            </div>
          </div>
        </div>

        {/* False-Positive Filter / Refuted Findings */}
        <div className="fc-panel flex flex-col justify-between gap-2 p-3.5">
          <div>
            <div className="text-[11px] font-medium text-[var(--fc-text-muted)]">
              False-Positive Filter
            </div>
            <div className="fc-mono mt-1 text-2xl font-semibold tracking-tight text-[var(--fc-blue)]">
              {formatPct(t.false_positive_filter_rate)}
            </div>
          </div>
          <div className="space-y-1.5">
            <div className="fc-meter-track">
              <div
                style={{
                  width: `${falsePositiveFilterPct}%`,
                  backgroundColor: "var(--fc-blue)",
                }}
              />
            </div>
            <div className="text-[11px] text-[var(--fc-text-secondary)]">
              {refutedCount} refuted finding{refutedCount === 1 ? "" : "s"}
            </div>
          </div>
        </div>

        {/* 4-Stage Human-Readable P50 / P95 Latency */}
        <div className="fc-panel flex flex-col justify-between gap-2 p-3.5">
          <div className="text-[11px] font-medium text-[var(--fc-text-muted)]">
            Stage P50 / P95 Latency
          </div>
          <div className="fc-mono space-y-1.5 text-[11px]">
            {latencyRows.map((row) => (
              <div key={row.label} className="space-y-0.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[var(--fc-text-secondary)]">
                    {row.label}
                  </span>
                  <span className="truncate">
                    {formatDurationMs(row.p50)} / {formatDurationMs(row.p95)}
                  </span>
                </div>
                <div className="relative h-1.5 overflow-hidden rounded-full bg-[var(--fc-surface-muted)]">
                  <div
                    className="absolute inset-y-0 left-0 rounded-full opacity-35"
                    style={{
                      width: `${Math.max((row.p95 / maxLatencyMs) * 100, row.p95 > 0 ? 6 : 0)}%`,
                      backgroundColor: row.color,
                    }}
                  />
                  <div
                    className="absolute inset-y-0 left-0 rounded-full"
                    style={{
                      width: `${Math.max((row.p50 / maxLatencyMs) * 100, row.p50 > 0 ? 4 : 0)}%`,
                      backgroundColor: row.color,
                    }}
                  />
                </div>
              </div>
            ))}
          </div>
        </div>
      </section>

      {/* Diagnostics & Advisory Suggestions */}
      <div className="grid gap-4 lg:grid-cols-2">
        {/* Improvement Suggestions (Read-Only Advisor) */}
        <section className="fc-panel flex flex-col overflow-hidden">
          <header className="fc-hairline-b flex flex-wrap items-center justify-between gap-2 px-4 py-3">
            <div className="flex items-center gap-2">
              <Lightbulb className="h-4 w-4 text-[var(--fc-amber)]" />
              <div>
                <div className="text-xs font-semibold">
                  Advisory Improvement Suggestions
                </div>
                <div className="text-[11px] text-[var(--fc-text-muted)]">
                  Read-only diagnostics — zero automatic config or code
                  self-mutation
                </div>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <div
                className="flex items-center gap-1 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-0.5"
                role="group"
                aria-label="Filter suggestions by resolution"
              >
                <button
                  type="button"
                  aria-pressed={suggestionScope === "unresolved"}
                  onClick={() => setSuggestionScope("unresolved")}
                  className={`cursor-pointer rounded-md border px-2 py-0.5 text-[11px] transition-all ${
                    suggestionScope === "unresolved"
                      ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] font-semibold text-[var(--fc-text)] shadow-2xs"
                      : "border-transparent bg-transparent font-medium text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                  }`}
                >
                  Unresolved Risks Only
                </button>
                <button
                  type="button"
                  aria-pressed={suggestionScope === "all"}
                  onClick={() => setSuggestionScope("all")}
                  className={`cursor-pointer rounded-md border px-2 py-0.5 text-[11px] transition-all ${
                    suggestionScope === "all"
                      ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] font-semibold text-[var(--fc-text)] shadow-2xs"
                      : "border-transparent bg-transparent font-medium text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                  }`}
                >
                  Include Resolved History
                </button>
              </div>

              <span className="fc-pill fc-pill-neutral fc-mono">
                {visibleSuggestions.length}
              </span>
            </div>
          </header>

          <div className="flex-1 space-y-3 bg-[var(--fc-surface-recessed)] p-4">
            {visibleSuggestions.length === 0 ? (
              <div className="py-6 text-center text-xs text-[var(--fc-text-muted)]">
                {suggestionScope === "unresolved" && suggestions.length > 0
                  ? "No unresolved advisory risks. Switch to Include Resolved History to inspect past suggestions."
                  : "No active advisory suggestions. Execution pipeline is clean."}
              </div>
            ) : (
              visibleSuggestions.map((sug) => (
                <article
                  key={sug.id}
                  className={`fc-card space-y-2 p-3.5 ${
                    sug.resolved ? "opacity-75" : ""
                  }`}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="fc-mono text-xs font-semibold">
                        {sug.id}
                      </span>
                      <StatusBadge value={sug.severity} variant="severity" />
                      <span className="fc-pill fc-pill-neutral">
                        {sug.category}
                      </span>
                      {sug.resolved ? (
                        <span className="fc-pill fc-pill-emerald">
                          Resolved
                        </span>
                      ) : null}
                    </div>
                  </div>
                  <div className="text-xs font-semibold">{sug.title}</div>
                  <div className="text-xs text-[var(--fc-text-secondary)]">
                    {sug.evidence}
                  </div>
                  <div className="text-[11px] text-[var(--fc-text-muted)]">
                    {sug.action_hint}
                  </div>
                  <CopyCommand command={sug.cli_command} compact />
                </article>
              ))
            )}
          </div>
        </section>

        {/* Scannable Collapsible Failure Clusters */}
        <section className="fc-panel flex flex-col overflow-hidden">
          <header className="fc-hairline-b flex items-center justify-between px-4 py-3">
            <div className="flex items-center gap-2">
              <Activity className="h-4 w-4 text-[var(--fc-blue)]" />
              <div>
                <div className="text-xs font-semibold">
                  Recurring Failure Clusters
                </div>
                <div className="text-[11px] text-[var(--fc-text-muted)]">
                  Aggregated boundary violations, circuit breakers, and blocking
                  categories
                </div>
              </div>
            </div>
            <span className="fc-pill fc-pill-neutral fc-mono">
              {clusters.length}
            </span>
          </header>

          <div className="flex-1 space-y-2.5 bg-[var(--fc-surface-recessed)] p-4">
            {clusters.length === 0 ? (
              <div className="py-6 text-center text-xs text-[var(--fc-text-muted)]">
                Zero failure clusters recorded.
              </div>
            ) : (
              clusters.map((cluster) => {
                const isExpanded = Boolean(
                  expandedClusters[cluster.cluster_key],
                );
                const summaryTitle = summarizeClusterTitle(cluster);
                const hasReasonDetail = Boolean(cluster.sample_reason?.trim());

                return (
                  <div
                    key={cluster.cluster_key}
                    data-failure-cluster={cluster.cluster_key}
                    className="fc-card space-y-2 p-3"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <button
                        type="button"
                        onClick={() => toggleCluster(cluster.cluster_key)}
                        aria-expanded={isExpanded}
                        className="flex min-w-0 flex-1 cursor-pointer items-center gap-1.5 border-0 bg-transparent p-0 text-left"
                      >
                        {isExpanded ? (
                          <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[var(--fc-text-muted)]" />
                        ) : (
                          <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[var(--fc-text-muted)]" />
                        )}
                        <code className="fc-mono shrink-0 text-xs font-semibold text-[var(--fc-text)]">
                          {cluster.cluster_key}
                        </code>
                        <span className="truncate text-xs text-[var(--fc-text-secondary)]">
                          {summaryTitle}
                        </span>
                      </button>

                      <span className="fc-pill fc-pill-amber fc-mono shrink-0">
                        {cluster.count}x
                      </span>
                    </div>

                    {isExpanded && hasReasonDetail && (
                      <div className="fc-panel-muted p-2.5 text-xs leading-relaxed text-[var(--fc-text-secondary)]">
                        {cluster.sample_reason}
                      </div>
                    )}

                    {cluster.affected_specs &&
                      cluster.affected_specs.length > 0 && (
                        <div className="flex flex-wrap gap-1 pt-0.5">
                          {cluster.affected_specs.map((specId) => (
                            <button
                              key={specId}
                              type="button"
                              onClick={() => onSelectSpec(specId)}
                              className="fc-btn !px-2 !py-0.5 fc-mono !text-[11px]"
                            >
                              {specId}
                            </button>
                          ))}
                        </div>
                      )}
                  </div>
                );
              })
            )}
          </div>
        </section>
      </div>

      {/* Reviewer-Isolated Git Lessons Catalog */}
      <section className="fc-panel overflow-hidden">
        <header className="fc-hairline-b flex flex-wrap items-center justify-between gap-3 px-4 py-3">
          <div className="flex items-center gap-2.5">
            <BookOpen className="h-4 w-4 text-[var(--fc-emerald)]" />
            <div className="space-y-1">
              <div className="text-xs font-semibold">
                Git-Persisted Engineering Lessons (specs/lessons/*.yaml)
              </div>
              <div className="inline-flex items-center gap-1.5 rounded-full border border-[var(--fc-emerald-border)] bg-[var(--fc-emerald-bg)] px-2.5 py-0.5 text-[11px] font-medium text-[var(--fc-emerald)]">
                <ShieldCheck className="h-3.5 w-3.5 shrink-0" />
                <span>
                  Epistemic Isolation: Active lessons inject into Coding &amp;
                  Auto-Fix only — never into Independent Review
                </span>
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <label className="fc-panel-muted flex items-center gap-1.5 px-2.5 py-1 text-xs">
              <Search className="h-3.5 w-3.5 shrink-0 text-[var(--fc-text-muted)]" />
              <input
                type="search"
                aria-label="Search lessons"
                value={lessonQuery}
                onChange={(e) => setLessonQuery(e.target.value)}
                placeholder="Search lessons..."
                className="w-44 border-0 bg-transparent text-xs text-[var(--fc-text)] outline-none placeholder:text-[var(--fc-text-muted)]"
              />
            </label>

            <div
              className="flex items-center gap-1 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-1"
              role="group"
              aria-label="Filter lessons"
            >
              {["all", "active", "candidate", "archived"].map((st) => (
                <button
                  key={st}
                  type="button"
                  onClick={() => setLessonFilter(st)}
                  className={`cursor-pointer rounded-md border px-2.5 py-1 uppercase text-[11px] transition-all ${
                    lessonFilter === st
                      ? "border-[var(--fc-border-strong)] bg-[var(--fc-surface)] font-semibold text-[var(--fc-text)] shadow-2xs"
                      : "border-transparent bg-transparent font-medium text-[var(--fc-text-secondary)] hover:text-[var(--fc-text)]"
                  }`}
                >
                  {st}
                </button>
              ))}
            </div>
          </div>
        </header>

        <div className="grid gap-3 bg-[var(--fc-surface-recessed)] p-4 md:grid-cols-2">
          {filteredLessons.length === 0 ? (
            <div className="col-span-2 py-6 text-center text-xs text-[var(--fc-text-muted)]">
              No lessons matching filter.
            </div>
          ) : (
            filteredLessons.map((lesson, idx) => (
              <article
                key={`${lesson.id}-${idx}`}
                className="fc-card space-y-2.5 p-3.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <span className="fc-mono text-xs font-semibold">
                      {lesson.id}
                    </span>
                    <StatusBadge
                      value={lesson.status ?? "candidate"}
                      variant="lesson"
                    />
                  </div>
                  {lesson.source_run_id ? (
                    onOpenRun ? (
                      <button
                        type="button"
                        onClick={() =>
                          onOpenRun(lesson.source_run_id!, activeProject)
                        }
                        aria-label={`Open source run ${lesson.source_run_id}`}
                        className="fc-btn fc-mono !px-2 !py-0.5 !text-[11px]"
                      >
                        <Play className="h-2.5 w-2.5 text-[var(--fc-accent)]" />
                        <span>source: {lesson.source_run_id}</span>
                      </button>
                    ) : (
                      <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                        source: {lesson.source_run_id}
                      </span>
                    )
                  ) : null}
                </div>

                <div className="text-xs font-semibold">{lesson.title}</div>

                <div className="flex flex-wrap gap-1.5 text-[11px]">
                  {(lesson.applies_to_kinds ?? []).map((kind) => (
                    <StatusBadge key={kind} value={kind} variant="kind" />
                  ))}
                  {(lesson.path_globs ?? []).map((glob) => (
                    <code
                      key={glob}
                      className="fc-pill fc-pill-neutral fc-mono"
                    >
                      {glob}
                    </code>
                  ))}
                </div>

                <div className="fc-panel-muted space-y-1 p-2.5 text-xs">
                  <div>
                    <span className="font-medium text-[var(--fc-text-muted)]">
                      Cue:{" "}
                    </span>
                    <span>{lesson.cue}</span>
                  </div>
                  <div>
                    <span className="font-medium text-[var(--fc-text-muted)]">
                      Guidance:{" "}
                    </span>
                    <span>{lesson.guidance}</span>
                  </div>
                  {lesson.counterexample ? (
                    <div>
                      <span className="font-medium text-[var(--fc-text-muted)]">
                        Counterexample:{" "}
                      </span>
                      <span className="text-[var(--fc-text-secondary)]">
                        {lesson.counterexample}
                      </span>
                    </div>
                  ) : null}
                </div>

                {lesson.status === "candidate" && (
                  <CopyCommand
                    command={`forgecruise lesson activate ${lesson.id}${
                      activeProject ? ` --project ${activeProject}` : ""
                    }`}
                    compact
                  />
                )}
              </article>
            ))
          )}
        </div>
      </section>
        </>
      )}
    </div>
  );
}
