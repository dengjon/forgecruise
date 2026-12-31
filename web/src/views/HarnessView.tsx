import {
  Activity,
  BookOpen,
  ChevronDown,
  ChevronRight,
  Clock,
  FolderGit2,
  Lightbulb,
  Play,
  Search,
  ShieldCheck,
  User,
} from "lucide-react";
import { useMemo, useState } from "react";
import type {
  ClusterEvidence,
  FailureCluster,
  HarnessSnapshot,
  Lesson,
  OverviewResponse,
} from "../api/client";
import {
  BoundaryPolicyBadges,
  FindingCategoryBadge,
} from "../components/BoundarySignals";
import { CopyCommand } from "../components/CopyCommand";
import { ResearchPortfolioPanel } from "../components/ResearchSignals";
import { StatusBadge } from "../components/StatusBadge";
import {
  formatDurationMs,
  formatMeasuredDurationMs,
  formatRelativeTime,
  quoteShellArg,
} from "../utils/format";

interface HarnessViewProps {
  harness: HarnessSnapshot | null;
  overview?: OverviewResponse | null;
  allowedPathsMode?: OverviewResponse["allowed_paths_mode"] | null;
  testIntegrityMode?: OverviewResponse["test_integrity_mode"] | null;
  activeProject?: string | null;
  activeOwner?: string | null;
  defaultMaxAutofixRounds?: number | null;
  onSelectSpec: (specId: string, projectId?: string | null) => void;
  onOpenRun?: (runId: string, projectId?: string | null) => void;
}

type SuggestionScope = "unresolved" | "all";
type LessonHealthSummary = NonNullable<
  HarnessSnapshot["lesson_health"]
>[number];
type LessonHealthFlag = NonNullable<LessonHealthSummary["flags"]>[number];

const LESSON_HEALTH_FLAG_META: Record<
  LessonHealthFlag,
  { label: string; tone: "rose" | "emerald" | "amber" | "neutral"; projectOnly?: boolean }
> = {
  deprecated_rebound: { label: "Rebound", tone: "rose" },
  ineffective: { label: "Ineffective", tone: "rose" },
  graduation_ready: {
    label: "Graduation Ready",
    tone: "emerald",
    projectOnly: true,
  },
  deprecated_safe_to_archive: {
    label: "Safe to Archive",
    tone: "emerald",
    projectOnly: true,
  },
  dormant: { label: "Dormant", tone: "neutral", projectOnly: true },
  review_due: { label: "Review Due", tone: "amber" },
  candidate_stale: { label: "Stale Candidate", tone: "amber" },
  glob_zero_match: { label: "0 Glob Matches", tone: "rose" },
  glob_partial_miss: { label: "Partial Glob Miss", tone: "amber" },
  high_code_churn: { label: "High Churn", tone: "amber" },
};

function buildLessonActionCommand(
  lesson: Lesson,
  health: LessonHealthSummary | null,
  lessonProjectId: string | null,
): string | null {
  const projFlag = lessonProjectId
    ? ` -p ${quoteShellArg(lessonProjectId)}`
    : "";
  const quotedId = quoteShellArg(lesson.id);
  const flags = new Set<LessonHealthFlag>(health?.flags ?? []);
  const isProjectScope = health?.evidence_scope === "project";

  if (
    lesson.status === "candidate" ||
    (lesson.status === "deprecated" && flags.has("deprecated_rebound"))
  ) {
    return `forgecruise lesson activate ${quotedId}${projFlag}`;
  }
  if (
    lesson.status === "deprecated" &&
    flags.has("deprecated_safe_to_archive") &&
    isProjectScope
  ) {
    return `forgecruise lesson archive ${quotedId}${projFlag}`;
  }
  if (
    flags.has("ineffective") ||
    (flags.has("graduation_ready") && isProjectScope)
  ) {
    return `forgecruise lesson audit${projFlag}`;
  }
  if (flags.has("review_due")) {
    return `forgecruise lesson validate ${quotedId}${projFlag}`;
  }
  if (flags.has("dormant") && isProjectScope) {
    return `forgecruise lesson deprecate ${quotedId}${projFlag}`;
  }
  return null;
}

function formatPct(rate: number | undefined): string {
  return `${Math.round((rate ?? 0) * 100)}%`;
}

function toNonNegativeInt(value: number | undefined): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) {
    return 0;
  }
  return Math.floor(value);
}

function computeDeliveryRecovery(
  cluster: Pick<FailureCluster, "affected_deliveries" | "merged_deliveries">,
): { affected: number; merged: number; pct: number } | null {
  const affected = toNonNegativeInt(cluster.affected_deliveries);
  if (affected <= 0) return null;
  const merged = Math.min(toNonNegativeInt(cluster.merged_deliveries), affected);
  return {
    affected,
    merged,
    pct: Math.round((merged / affected) * 100),
  };
}

function truncateExcerpt(raw: string | undefined, maxLen: number): string {
  const trimmed = (raw ?? "").trim();
  if (!trimmed) return "";
  if (trimmed.length <= maxLen) return trimmed;
  return `${trimmed.slice(0, maxLen - 3).trimEnd()}...`;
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
  overview = null,
  allowedPathsMode = null,
  testIntegrityMode = null,
  activeProject = null,
  activeOwner = null,
  defaultMaxAutofixRounds = null,
  onSelectSpec,
  onOpenRun,
}: HarnessViewProps) {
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
  const lessonHealthByKey = useMemo(() => {
    const map = new Map<string, LessonHealthSummary>();
    for (const item of harness?.lesson_health ?? []) {
      const scopeProject = item.project_id ?? activeProject ?? "";
      map.set(`${scopeProject}\0${item.lesson_id}`, item);
    }
    return map;
  }, [harness?.lesson_health, activeProject]);
  const nonProjectHealthScopes = useMemo(() => {
    const scopes = new Set<string>();
    for (const item of harness?.lesson_health ?? []) {
      if (item.evidence_scope && item.evidence_scope !== "project") {
        scopes.add(item.evidence_scope);
      }
    }
    return scopes;
  }, [harness?.lesson_health]);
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
  const autofixBudget =
    defaultMaxAutofixRounds != null && defaultMaxAutofixRounds > 0
      ? defaultMaxAutofixRounds
      : null;
  const autofixPct =
    autofixBudget != null
      ? Math.min(((t.avg_autofix_rounds ?? 0) / autofixBudget) * 100, 100)
      : (t.avg_autofix_rounds ?? 0) > 0
        ? 100
        : 0;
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

  const effectiveAllowedPathsMode =
    allowedPathsMode ?? overview?.allowed_paths_mode ?? null;
  const effectiveTestIntegrityMode =
    testIntegrityMode ?? overview?.test_integrity_mode ?? null;

  return (
    <div className="space-y-4">
      {(activeProject ||
        activeOwner ||
        effectiveAllowedPathsMode ||
        effectiveTestIntegrityMode) && (
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--fc-text-secondary)]">
          <div className="flex flex-wrap items-center gap-2">
            {(activeProject || activeOwner) && (
              <>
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
              </>
            )}
          </div>
          <BoundaryPolicyBadges
            allowedPathsMode={effectiveAllowedPathsMode}
            testIntegrityMode={effectiveTestIntegrityMode}
          />
        </div>
      )}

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

      {/* Isolated Research SPIKE Portfolio Telemetry */}
      {harness.research_portfolio ? (
        <ResearchPortfolioPanel portfolio={harness.research_portfolio} />
      ) : null}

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
                      <FindingCategoryBadge category={sug.category} />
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
                  Local structured incidents, delivery recovery (later merge is
                  distinct from defect resolution), and measured step effort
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
                const clusterStateKey = `${cluster.project_id ?? ""}:${cluster.cluster_key}`;
                const isExpanded = Boolean(expandedClusters[clusterStateKey]);
                const summaryTitle = summarizeClusterTitle(cluster);
                const hasReasonDetail = Boolean(cluster.sample_reason?.trim());
                const normalizedCat = cluster.category.trim().toLowerCase();
                const isGovernanceCluster =
                  normalizedCat === "test_integrity" ||
                  normalizedCat === "scope_drift" ||
                  cluster.cluster_key === "review:test_integrity" ||
                  cluster.cluster_key === "review:scope_drift";
                const clusterProjectId =
                  cluster.project_id ?? activeProject ?? null;
                const firstAffectedSpec = cluster.affected_specs?.[0] ?? null;
                const governanceCli = firstAffectedSpec
                  ? `forgecruise spec show ${quoteShellArg(firstAffectedSpec)}${
                      clusterProjectId
                        ? ` -p ${quoteShellArg(clusterProjectId)}`
                        : ""
                    }`
                  : `forgecruise harness diagnose${
                      clusterProjectId
                        ? ` -p ${quoteShellArg(clusterProjectId)}`
                        : ""
                    }`;

                const recovery = computeDeliveryRecovery(cluster);
                const measuredCount = toNonNegativeInt(cluster.measured_count);
                const measuredMs =
                  typeof cluster.measured_ms === "number" &&
                  Number.isFinite(cluster.measured_ms) &&
                  cluster.measured_ms >= 0
                    ? cluster.measured_ms
                    : 0;
                const effortLabel = formatMeasuredDurationMs(
                  measuredMs,
                  measuredCount,
                );
                const affectedAttempts = toNonNegativeInt(
                  cluster.affected_attempts,
                );
                const occurrenceCount = toNonNegativeInt(
                  cluster.occurrence_count,
                );
                const evidenceItems: ClusterEvidence[] = (
                  cluster.latest_evidence ?? []
                ).filter((item) => Boolean(item && item.run_id?.trim()));
                const visibleEvidence = isExpanded
                  ? evidenceItems
                  : evidenceItems.slice(0, 1);

                return (
                  <div
                    key={clusterStateKey}
                    data-failure-cluster={cluster.cluster_key}
                    className="fc-card space-y-2 p-3"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <button
                        type="button"
                        onClick={() => toggleCluster(clusterStateKey)}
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
                        {isGovernanceCluster ? (
                          <FindingCategoryBadge category={cluster.category} />
                        ) : null}
                        <span className="truncate text-xs text-[var(--fc-text-secondary)]">
                          {summaryTitle}
                        </span>
                      </button>

                      <span className="fc-pill fc-pill-amber fc-mono shrink-0">
                        {cluster.count}x
                      </span>
                    </div>

                    {/* Incident Recovery & Measured Step Effort Strip */}
                    <div
                      data-cluster-metrics={cluster.cluster_key}
                      className="flex flex-wrap items-center gap-1.5 text-[11px]"
                    >
                      {recovery ? (
                        <span
                          data-cluster-recovery={cluster.cluster_key}
                          className={`fc-pill fc-mono ${
                            recovery.merged >= recovery.affected
                              ? "fc-pill-emerald"
                              : recovery.merged > 0
                                ? "fc-pill-blue"
                                : "fc-pill-neutral"
                          }`}
                          title="Deliveries affected by this cluster that later merged. Delivery recovery is tracked separately from underlying defect resolution."
                        >
                          Later merged: {recovery.merged}/{recovery.affected}{" "}
                          {recovery.affected === 1 ? "delivery" : "deliveries"}{" "}
                          ({recovery.pct}%)
                        </span>
                      ) : null}

                      <span
                        data-cluster-effort={cluster.cluster_key}
                        className="fc-pill fc-pill-neutral fc-mono"
                        title={
                          measuredCount > 0
                            ? `Accumulated elapsed duration across ${measuredCount} measured step(s)`
                            : "No steps in this cluster recorded a measured elapsed duration"
                        }
                      >
                        <Clock className="h-3 w-3 shrink-0 opacity-70" />
                        {measuredCount > 0
                          ? `Effort: ${effortLabel} (${measuredCount} measured ${
                              measuredCount === 1 ? "step" : "steps"
                            })`
                          : "Effort: Unmeasured"}
                      </span>

                      {affectedAttempts > 0 ? (
                        <span className="fc-pill fc-pill-neutral fc-mono">
                          {affectedAttempts}{" "}
                          {affectedAttempts === 1 ? "attempt" : "attempts"}
                        </span>
                      ) : null}

                      {occurrenceCount > 0 &&
                      occurrenceCount !== cluster.count ? (
                        <span className="fc-pill fc-pill-neutral fc-mono">
                          {occurrenceCount} occurrences
                        </span>
                      ) : null}
                    </div>

                    {recovery ? (
                      <div
                        data-cluster-recovery-note={cluster.cluster_key}
                        className="text-[11px] text-[var(--fc-text-muted)]"
                      >
                        Later delivery merge tracks recovery only — not whether
                        the underlying defect is resolved.
                      </div>
                    ) : null}

                    {isExpanded && hasReasonDetail && (
                      <div className="fc-panel-muted p-2.5 text-xs leading-relaxed text-[var(--fc-text-secondary)]">
                        {cluster.sample_reason}
                      </div>
                    )}

                    {/* Bounded Redacted Failing-Attempt Evidence & Scoped Drill-Down */}
                    {visibleEvidence.length > 0 && (
                      <div
                        data-cluster-evidence-list={cluster.cluster_key}
                        className="space-y-2 pt-0.5"
                      >
                        {visibleEvidence.map((ev, evIdx) => {
                          const evProjectId =
                            ev.project_id ??
                            cluster.project_id ??
                            activeProject ??
                            null;
                          const evDurationLabel = formatMeasuredDurationMs(
                            ev.duration_ms,
                            Boolean(ev.duration_measured),
                          );
                          const evRelTime = formatRelativeTime(ev.occurred_at);
                          const evExcerpt = truncateExcerpt(
                            ev.excerpt,
                            isExpanded ? 800 : 280,
                          );

                          return (
                            <div
                              key={`${evProjectId ?? "default"}:${ev.run_id}:${ev.step_id ?? evIdx}`}
                              data-cluster-evidence={ev.run_id}
                              className="fc-panel-muted space-y-1.5 p-2.5 text-xs"
                            >
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
                                  {ev.project_id && !activeProject ? (
                                    <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
                                      <FolderGit2 className="h-2.5 w-2.5 opacity-70" />
                                      {ev.project_id}
                                    </span>
                                  ) : null}
                                  <span className="fc-mono font-medium text-[var(--fc-text)]">
                                    {ev.spec_id}
                                  </span>
                                  {ev.step_kind ? (
                                    <span className="fc-pill fc-pill-neutral fc-mono !text-[10.5px]">
                                      {ev.step_kind}
                                    </span>
                                  ) : null}
                                  {ev.outcome_code ? (
                                    <span className="fc-pill fc-pill-rose fc-mono !text-[10.5px]">
                                      {ev.outcome_code}
                                    </span>
                                  ) : null}
                                  {typeof ev.round_num === "number" ? (
                                    <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                                      round {ev.round_num}
                                    </span>
                                  ) : null}
                                  <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                                    {evDurationLabel}
                                  </span>
                                  {evRelTime ? (
                                    <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                                      · {evRelTime}
                                    </span>
                                  ) : null}
                                </div>

                                {onOpenRun ? (
                                  <button
                                    type="button"
                                    onClick={() =>
                                      onOpenRun(ev.run_id, evProjectId)
                                    }
                                    aria-label={`Inspect failing attempt ${ev.run_id}`}
                                    className="fc-btn fc-mono shrink-0 !px-2 !py-0.5 !text-[11px]"
                                  >
                                    <Play className="h-2.5 w-2.5 text-[var(--fc-accent)]" />
                                    <span>Inspect {ev.run_id}</span>
                                  </button>
                                ) : (
                                  <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                                    {ev.run_id}
                                  </span>
                                )}
                              </div>

                              {ev.summary?.trim() ? (
                                <div className="text-[11px] text-[var(--fc-text-secondary)]">
                                  {ev.summary.trim()}
                                </div>
                              ) : null}

                              {evExcerpt ? (
                                <pre
                                  data-evidence-excerpt={ev.run_id}
                                  className="fc-mono m-0 max-h-24 overflow-x-auto overflow-y-auto whitespace-pre-wrap break-words rounded border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2 py-1.5 text-[11px] leading-relaxed text-[var(--fc-text-secondary)]"
                                >
                                  {evExcerpt}
                                </pre>
                              ) : null}
                            </div>
                          );
                        })}

                        {!isExpanded && evidenceItems.length > 1 ? (
                          <button
                            type="button"
                            onClick={() => toggleCluster(clusterStateKey)}
                            className="cursor-pointer border-0 bg-transparent p-0 text-[11px] font-medium text-[var(--fc-accent)] hover:underline"
                          >
                            Show {evidenceItems.length - 1} more failing{" "}
                            {evidenceItems.length - 1 === 1
                              ? "attempt"
                              : "attempts"}
                          </button>
                        ) : null}
                      </div>
                    )}

                    {cluster.affected_specs &&
                      cluster.affected_specs.length > 0 && (
                        <div className="flex flex-wrap gap-1 pt-0.5">
                          {cluster.affected_specs.map((specId) => (
                            <button
                              key={specId}
                              type="button"
                              onClick={() =>
                                onSelectSpec(
                                  specId,
                                  cluster.project_id ?? activeProject,
                                )
                              }
                              className="fc-btn !px-2 !py-0.5 fc-mono !text-[11px]"
                            >
                              {specId}
                            </button>
                          ))}
                        </div>
                      )}

                    {isGovernanceCluster ? (
                      <CopyCommand command={governanceCli} compact />
                    ) : null}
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
              {["all", "active", "candidate", "deprecated", "archived"].map((st) => (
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

        {nonProjectHealthScopes.size > 0 && (
          <div
            data-lesson-health-scope-banner
            className="fc-hairline-b flex flex-wrap items-center gap-2 bg-[var(--fc-surface)] px-4 py-2 text-[11px] text-[var(--fc-text-secondary)]"
          >
            {nonProjectHealthScopes.has("owner_filtered") ? (
              <span className="fc-pill fc-pill-amber">
                Owner-scoped evidence — global dormancy, graduation, and archive
                signals suppressed
              </span>
            ) : null}
            {nonProjectHealthScopes.has("unavailable") ? (
              <span className="fc-pill fc-pill-rose">
                Runtime DB unavailable — lesson usage and recurrence metrics
                paused
              </span>
            ) : null}
          </div>
        )}

        <div className="grid gap-3 bg-[var(--fc-surface-recessed)] p-4 md:grid-cols-2">
          {filteredLessons.length === 0 ? (
            <div className="col-span-2 py-6 text-center text-xs text-[var(--fc-text-muted)]">
              No lessons matching filter.
            </div>
          ) : (
            filteredLessons.map((lesson, idx) => {
              const lessonProjectId = lesson.project_id ?? activeProject ?? null;
              const healthKey = `${lessonProjectId ?? ""}\0${lesson.id}`;
              const health = lessonHealthByKey.get(healthKey) ?? null;
              const visibleFlags = (health?.flags ?? []).filter((flag) => {
                const meta = LESSON_HEALTH_FLAG_META[flag];
                if (!meta) return false;
                if (meta.projectOnly && health?.evidence_scope !== "project") {
                  return false;
                }
                return true;
              });
              const actionCmd = buildLessonActionCommand(
                lesson,
                health,
                lessonProjectId,
              );
              const showHealthRow =
                health !== null ||
                Boolean(lesson.promotion_target) ||
                Boolean(lesson.superseded_by);

              return (
              <article
                key={`${lessonProjectId ?? "default"}:${lesson.id}-${idx}`}
                data-lesson-card={lesson.id}
                data-lesson-project={lessonProjectId ?? ""}
                className="fc-card space-y-2.5 p-3.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    {lesson.project_id && !activeProject ? (
                      <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
                        <FolderGit2 className="h-2.5 w-2.5 opacity-70" />
                        {lesson.project_id}
                      </span>
                    ) : null}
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
                          onOpenRun(lesson.source_run_id!, lessonProjectId)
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

                {showHealthRow && (
                  <div
                    data-lesson-health={lesson.id}
                    className="flex flex-wrap items-center gap-1.5 text-[11px]"
                  >
                    {health && health.evidence_scope !== "unavailable" ? (
                      <span className="fc-pill fc-pill-neutral fc-mono">
                        Injected {health.inject_runs_count}x
                      </span>
                    ) : null}
                    {health &&
                    health.evidence_scope !== "unavailable" &&
                    health.recurrence_runs_count != null ? (
                      <span
                        className={`fc-pill fc-mono ${
                          health.recurrence_runs_count > 0
                            ? "fc-pill-rose"
                            : "fc-pill-emerald"
                        }`}
                      >
                        Recurred {health.recurrence_runs_count}x
                      </span>
                    ) : null}
                    {health ? (
                      <span className="fc-pill fc-pill-neutral fc-mono">
                        Prompt {health.prompt_bytes} B
                      </span>
                    ) : null}
                    {visibleFlags.map((flag) => {
                      const meta = LESSON_HEALTH_FLAG_META[flag];
                      return (
                        <span
                          key={flag}
                          className={`fc-pill fc-pill-${meta.tone}`}
                        >
                          {meta.label}
                        </span>
                      );
                    })}
                    {lesson.promotion_target ? (
                      <span className="fc-pill fc-pill-blue fc-mono">
                        Promoted -&gt; {lesson.promotion_target}
                      </span>
                    ) : null}
                    {lesson.superseded_by ? (
                      <span className="fc-pill fc-pill-neutral fc-mono">
                        Superseded by {lesson.superseded_by}
                      </span>
                    ) : null}
                  </div>
                )}

                {health && health.evidence_scope !== "project" ? (
                  <div
                    data-lesson-scope-note={lesson.id}
                    className="text-[11px] text-[var(--fc-text-muted)]"
                  >
                    {health.evidence_scope === "owner_filtered"
                      ? "Owner-scoped evidence — global dormancy, graduation, and archive signals suppressed."
                      : "Runtime DB unavailable — usage and recurrence metrics paused."}
                  </div>
                ) : null}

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

                {actionCmd && <CopyCommand command={actionCmd} compact />}
              </article>
              );
            })
          )}
        </div>
      </section>
    </div>
  );
}
