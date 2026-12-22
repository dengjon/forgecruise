import {
  Activity,
  BookOpen,
  FolderGit2,
  Lightbulb,
  ShieldCheck,
  User,
} from "lucide-react";
import { useMemo, useState } from "react";
import type { HarnessSnapshot } from "../api/client";
import { CopyCommand } from "../components/CopyCommand";
import { StatusBadge } from "../components/StatusBadge";

interface HarnessViewProps {
  harness: HarnessSnapshot | null;
  activeProject?: string | null;
  activeOwner?: string | null;
  onSelectSpec: (specId: string) => void;
}

function formatPct(rate: number | undefined): string {
  return `${Math.round((rate ?? 0) * 100)}%`;
}

export function HarnessView({
  harness,
  activeProject = null,
  activeOwner = null,
  onSelectSpec,
}: HarnessViewProps) {
  const [lessonFilter, setLessonFilter] = useState<string>("all");

  const lessons = harness?.lessons ?? [];
  const filteredLessons = useMemo(() => {
    if (lessonFilter === "all") return lessons;
    return lessons.filter((item) => item.status === lessonFilter);
  }, [lessons, lessonFilter]);

  if (!harness) {
    return (
      <div className="fc-panel p-8 text-center text-xs text-[var(--fc-text-muted)]">
        Loading Harness telemetry and diagnostics...
      </div>
    );
  }

  const t = harness.telemetry;
  const clusters = harness.clusters ?? [];
  const suggestions = harness.suggestions ?? [];

  const totalRuns = Math.max(t.total_runs ?? 0, 1);
  const mergedPct = Math.min(((t.merged_runs ?? 0) / totalRuns) * 100, 100);
  const pausedPct = Math.min(((t.needs_human_runs ?? 0) / totalRuns) * 100, 100);
  const firstPassPct = Math.round((t.first_pass_review_rate ?? 0) * 100);
  const humanPct = Math.round((t.human_intervention_rate ?? 0) * 100);
  const autofixPct = Math.min(((t.avg_autofix_rounds ?? 0) / 2) * 100, 100);

  const maxLatencyMs = Math.max(
    t.coding_latency?.p95_ms ?? 0,
    t.review_latency?.p95_ms ?? 0,
    t.verify_latency?.p95_ms ?? 0,
    1,
  );

  const latencyRows = [
    {
      label: "code",
      p50: t.coding_latency?.p50_ms ?? 0,
      p95: t.coding_latency?.p95_ms ?? 0,
      color: "var(--fc-accent)",
    },
    {
      label: "rev",
      p50: t.review_latency?.p50_ms ?? 0,
      p95: t.review_latency?.p95_ms ?? 0,
      color: "var(--fc-emerald)",
    },
    {
      label: "ver",
      p50: t.verify_latency?.p50_ms ?? 0,
      p95: t.verify_latency?.p95_ms ?? 0,
      color: "var(--fc-blue)",
    },
  ];

  return (
    <div className="space-y-4">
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

      {/* KPI Strip */}
      <section
        aria-label="Harness KPI strip"
        className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5"
      >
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
              <div
                style={{
                  width: `${mergedPct}%`,
                  backgroundColor: "var(--fc-emerald)",
                }}
              />
              <div
                style={{
                  width: `${pausedPct}%`,
                  backgroundColor: "var(--fc-amber)",
                }}
              />
            </div>
            <div className="text-[11px] text-[var(--fc-text-secondary)]">
              {t.merged_runs ?? 0} merged · {t.needs_human_runs ?? 0} paused
            </div>
          </div>
        </div>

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

        <div className="fc-panel flex flex-col justify-between gap-2 p-3.5">
          <div className="text-[11px] font-medium text-[var(--fc-text-muted)]">
            Stage P50 / P95 Latency
          </div>
          <div className="fc-mono space-y-1.5 text-[11px]">
            {latencyRows.map((row) => (
              <div key={row.label} className="space-y-0.5">
                <div className="flex items-center justify-between">
                  <span className="text-[var(--fc-text-secondary)]">
                    {row.label}
                  </span>
                  <span>
                    {row.p50} / {row.p95}ms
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
          <header className="fc-hairline-b flex items-center justify-between px-4 py-3">
            <div className="flex items-center gap-2">
              <Lightbulb className="h-4 w-4 text-[var(--fc-amber)]" />
              <div>
                <div className="text-xs font-semibold">
                  Advisory Improvement Suggestions
                </div>
                <div className="text-[11px] text-[var(--fc-text-muted)]">
                  Read-only diagnostics — zero automatic config or code self-mutation
                </div>
              </div>
            </div>
            <span className="fc-pill fc-pill-neutral fc-mono">
              {suggestions.length}
            </span>
          </header>

          <div className="flex-1 space-y-3 bg-[var(--fc-surface-recessed)] p-4">
            {suggestions.length === 0 ? (
              <div className="py-6 text-center text-xs text-[var(--fc-text-muted)]">
                No active advisory suggestions. Execution pipeline is clean.
              </div>
            ) : (
              suggestions.map((sug) => (
                <article key={sug.id} className="fc-card space-y-2 p-3.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className="fc-mono text-xs font-semibold">
                        {sug.id}
                      </span>
                      <StatusBadge value={sug.severity} variant="severity" />
                      <span className="fc-pill fc-pill-neutral">
                        {sug.category}
                      </span>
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

        {/* Failure & Bottleneck Clusters */}
        <section className="fc-panel flex flex-col overflow-hidden">
          <header className="fc-hairline-b flex items-center justify-between px-4 py-3">
            <div className="flex items-center gap-2">
              <Activity className="h-4 w-4 text-[var(--fc-blue)]" />
              <div>
                <div className="text-xs font-semibold">
                  Recurring Failure Clusters
                </div>
                <div className="text-[11px] text-[var(--fc-text-muted)]">
                  Aggregated boundary violations, circuit breakers, and blocking categories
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
              clusters.map((cluster) => (
                <div key={cluster.cluster_key} className="fc-card space-y-1.5 p-3.5">
                  <div className="flex items-center justify-between gap-2">
                    <code className="fc-mono text-xs font-semibold">
                      {cluster.cluster_key}
                    </code>
                    <span className="fc-pill fc-pill-amber fc-mono">
                      {cluster.count}x
                    </span>
                  </div>
                  <div className="text-xs text-[var(--fc-text-secondary)]">
                    {cluster.sample_reason}
                  </div>
                  {cluster.affected_specs && cluster.affected_specs.length > 0 && (
                    <div className="flex flex-wrap gap-1 pt-1">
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
              ))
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
                  Epistemic Isolation: Active lessons inject into Coding &amp; Auto-Fix only — never into Independent Review
                </span>
              </div>
            </div>
          </div>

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
                    <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
                      source: {lesson.source_run_id}
                    </span>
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
    </div>
  );
}
