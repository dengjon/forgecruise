import {
  AlertTriangle,
  BarChart3,
  CheckCircle2,
  FlaskConical,
  Gauge,
  History,
  ShieldAlert,
  ShieldCheck,
  ShieldOff,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  fetchSpecResearch,
  type ResearchDecisionSummary,
  type ResearchDetailResponse,
  type ResearchPortfolioSummary,
  type ResearchTrialSummary,
} from "../api/client";
import { formatRelativeTime } from "../utils/format";
import { MarkdownContent } from "../utils/markdown";
import { CopyCommand } from "./CopyCommand";

function findingToneClass(finding: string | null | undefined): string {
  switch ((finding ?? "").toLowerCase()) {
    case "supported":
    case "framed":
      return "fc-pill-emerald";
    case "falsified":
    case "invalid":
      return "fc-pill-rose";
    case "inconclusive":
      return "fc-pill-amber";
    default:
      return "fc-pill-neutral";
  }
}

function formatRatioPct(ratio: number | null | undefined): string | null {
  if (typeof ratio !== "number" || !Number.isFinite(ratio) || ratio < 0) {
    return null;
  }
  return `${Math.round(ratio * 100)}%`;
}

function formatScore(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "-";
  if (Number.isInteger(value)) return String(value);
  return value.toFixed(4).replace(/\.?0+$/, "");
}

function formatBytes(value: number | undefined): string {
  const bytes = typeof value === "number" && Number.isFinite(value) ? value : 0;
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}

interface ResearchSummaryCardProps {
  summary: ResearchDecisionSummary;
  compact?: boolean;
}

export function ResearchSummaryCard({
  summary,
  compact = false,
}: ResearchSummaryCardProps) {
  const sizeClass = compact ? "!text-[10px]" : "";
  const utilPct = formatRatioPct(summary.budget_utilization_ratio);
  const actions = summary.admissible_actions ?? [];

  return (
    <div
      data-testid="research-summary-card"
      className="space-y-1.5 rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] p-2.5 text-xs"
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <span className={`fc-pill fc-pill-blue fc-mono ${sizeClass}`}>
          <FlaskConical className="h-3 w-3 shrink-0" />
          {summary.mode ? `Type ${summary.mode}` : "Research"} ·{" "}
          {summary.backend}
        </span>
        <span className={`fc-pill fc-pill-neutral fc-mono ${sizeClass}`}>
          {summary.substate}
        </span>
        {summary.finding ? (
          <span
            data-research-finding={summary.finding}
            className={`fc-pill fc-mono uppercase ${findingToneClass(summary.finding)} ${sizeClass}`}
          >
            {summary.finding}
          </span>
        ) : null}
        {summary.reusable_patch ? (
          <span className={`fc-pill fc-pill-emerald ${sizeClass}`}>
            Reusable Patch
          </span>
        ) : null}
        {summary.has_vetoes ? (
          <span
            data-research-veto="true"
            className={`fc-pill fc-pill-rose ${sizeClass}`}
          >
            <ShieldAlert className="h-3 w-3 shrink-0" />
            Veto / Audit Flag
          </span>
        ) : null}
      </div>

      <div className="fc-mono flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-[var(--fc-text-secondary)]">
        <span>attempt {summary.attempt_id}</span>
        <span>
          trials {summary.kept_count ?? 0}/{summary.trials_count ?? 0} kept
        </span>
        {utilPct ? <span>budget {utilPct}</span> : null}
        <span>rev {summary.active_revision ?? 0}</span>
      </div>

      {actions.length > 0 ? (
        <div className="flex flex-wrap items-center gap-1 text-[11px]">
          <span className="text-[var(--fc-text-muted)]">Admissible:</span>
          {actions.map((action) => (
            <span
              key={action}
              className={`fc-pill fc-pill-neutral fc-mono ${sizeClass}`}
            >
              {action}
            </span>
          ))}
        </div>
      ) : null}
    </div>
  );
}

interface TrialTrajectoryChartProps {
  trials: ResearchTrialSummary[];
  direction?: string | null;
}

function TrialTrajectoryChart({
  trials,
  direction,
}: TrialTrajectoryChartProps) {
  const scored = useMemo(
    () =>
      trials.filter(
        (tr): tr is ResearchTrialSummary & { claimed_score: number } =>
          typeof tr.claimed_score === "number" &&
          Number.isFinite(tr.claimed_score),
      ),
    [trials],
  );

  if (scored.length === 0) {
    return null;
  }

  const width = 360;
  const height = 84;
  const padX = 16;
  const padY = 12;
  const innerW = width - padX * 2;
  const innerH = height - padY * 2;

  const scores = scored.map((item) => item.claimed_score);
  const minVal = Math.min(...scores);
  const maxVal = Math.max(...scores);
  const span = maxVal - minVal;

  const points = scored.map((item, idx) => {
    const x =
      scored.length === 1
        ? padX + innerW / 2
        : padX + (idx / (scored.length - 1)) * innerW;
    const normY = span > 0 ? (item.claimed_score - minVal) / span : 0.5;
    const y = padY + (1 - normY) * innerH;
    return { x, y, item };
  });

  const polylinePoints = points
    .map((pt) => `${pt.x.toFixed(1)},${pt.y.toFixed(1)}`)
    .join(" ");

  return (
    <div
      data-testid="research-trial-curve"
      className="rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] p-2.5"
    >
      <div className="mb-1 flex items-center justify-between text-[10.5px] text-[var(--fc-text-muted)]">
        <span className="font-medium text-[var(--fc-text-secondary)]">
          Trial Trajectory ({scored.length} scored
          {direction ? ` · ${direction}` : ""})
        </span>
        <span className="fc-mono">
          min {formatScore(minVal)} · max {formatScore(maxVal)}
        </span>
      </div>
      <svg
        viewBox={`0 0 ${width} ${height}`}
        className="h-20 w-full overflow-visible"
        role="img"
        aria-label="Research trial trajectory curve"
      >
        <line
          x1={padX}
          y1={height - padY}
          x2={width - padX}
          y2={height - padY}
          stroke="var(--fc-border)"
          strokeWidth="1"
        />
        {points.length > 1 ? (
          <polyline
            fill="none"
            stroke="var(--fc-blue)"
            strokeWidth="2"
            strokeLinejoin="round"
            strokeLinecap="round"
            points={polylinePoints}
          />
        ) : null}
        {points.map((pt) => (
          <circle
            key={`${pt.item.seq}-${pt.item.trial_id}`}
            cx={pt.x}
            cy={pt.y}
            r="3.2"
            fill={
              pt.item.state === "completed"
                ? "var(--fc-emerald)"
                : pt.item.state === "invalid" || pt.item.state === "failed"
                  ? "var(--fc-rose)"
                  : "var(--fc-blue)"
            }
          >
            <title>
              seq {pt.item.seq} ({pt.item.trial_id}):{" "}
              {formatScore(pt.item.claimed_score)} [{pt.item.state}]
            </title>
          </circle>
        ))}
      </svg>
    </div>
  );
}

export interface ResearchSignalsPanelProps {
  specId: string;
  projectId?: string | null;
  runId?: string | null;
  attemptId?: string | null;
  researchEventRevision?: number;
  resetRevision?: number;
  initialDetail?: ResearchDetailResponse | null;
}

export function ResearchSignalsPanel({
  specId,
  projectId = null,
  runId = null,
  attemptId = null,
  researchEventRevision = 0,
  resetRevision = 0,
  initialDetail = null,
}: ResearchSignalsPanelProps) {
  const [detail, setDetail] = useState<ResearchDetailResponse | null>(
    initialDetail,
  );
  const [loading, setLoading] = useState<boolean>(!initialDetail);
  const [notFound, setNotFound] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const reqSeqRef = useRef(0);

  const scopeKey = `${specId}\0${projectId ?? ""}\0${runId ?? ""}\0${attemptId ?? ""}`;
  const prevScopeKeyRef = useRef(scopeKey);

  useEffect(() => {
    const scopeChanged = prevScopeKeyRef.current !== scopeKey;
    prevScopeKeyRef.current = scopeKey;

    if (initialDetail) {
      setDetail(initialDetail);
      setLoading(false);
      setNotFound(false);
      setError(null);
      return;
    }

    if (scopeChanged) {
      setDetail(null);
    }

    const seq = ++reqSeqRef.current;
    const controller = new AbortController();
    setLoading(true);
    setNotFound(false);
    setError(null);

    void fetchSpecResearch(specId, {
      project: projectId || undefined,
      runId: runId || undefined,
      attemptId: attemptId || undefined,
      signal: controller.signal,
    })
      .then((data) => {
        if (seq !== reqSeqRef.current) return;
        setDetail(data);
        setLoading(false);
        setNotFound(false);
        setError(null);
      })
      .catch((err: unknown) => {
        if (seq !== reqSeqRef.current || controller.signal.aborted) return;
        const status =
          err && typeof err === "object" && "status" in err
            ? (err as { status?: number }).status
            : undefined;
        if (status === 404) {
          setDetail(null);
          setNotFound(true);
          setLoading(false);
          setError(null);
          return;
        }
        setLoading(false);
        setError(
          err instanceof Error
            ? err.message
            : "Failed to load research lifecycle details",
        );
      });

    return () => {
      controller.abort();
    };
  }, [
    scopeKey,
    specId,
    projectId,
    runId,
    attemptId,
    researchEventRevision,
    resetRevision,
    initialDetail,
  ]);

  const activeDetail =
    detail &&
    detail.spec_id === specId &&
    (projectId == null || (detail.project_id ?? null) === projectId) &&
    (runId == null || detail.run_id === runId) &&
    (attemptId == null || detail.attempt_id === attemptId)
      ? detail
      : null;

  if (notFound) {
    return null;
  }

  if (loading && !activeDetail) {
    return (
      <div
        data-testid="research-signals-loading"
        className="fc-panel-muted p-3 text-xs text-[var(--fc-text-muted)]"
      >
        Loading research lifecycle telemetry...
      </div>
    );
  }

  if (error && !activeDetail) {
    return (
      <div
        role="alert"
        data-testid="research-signals-error"
        className="rounded-md border border-[var(--fc-rose-border)] bg-[var(--fc-rose-bg)] p-3 text-xs text-[var(--fc-rose)]"
      >
        {error}
      </div>
    );
  }

  if (!activeDetail) return null;

  const contract = activeDetail.contract_summary ?? null;
  const replay = activeDetail.observed_replay_summary ?? null;
  const audit = activeDetail.audit_summary ?? null;
  const budget = activeDetail.budget_ledger_summary ?? null;
  const trials = activeDetail.trials ?? [];
  const decisions = activeDetail.decision_history ?? [];
  const vetoes = audit?.deterministic_vetoes ?? [];
  const utilPct = formatRatioPct(budget?.utilization_ratio);
  const utilBarWidth =
    typeof budget?.utilization_ratio === "number" &&
    Number.isFinite(budget.utilization_ratio)
      ? Math.min(Math.max(budget.utilization_ratio * 100, 0), 100)
      : 0;
  const budgetOver =
    typeof budget?.utilization_ratio === "number" &&
    budget.utilization_ratio > 1.0;

  return (
    <section
      data-testid="research-signals-panel"
      data-research-attempt={activeDetail.attempt_id}
      data-research-run={activeDetail.run_id}
      aria-label={`Research lifecycle ${activeDetail.attempt_id}`}
      className="space-y-3 rounded-lg border border-[var(--fc-border-strong)] bg-[var(--fc-surface-recessed)] p-3.5 text-xs"
    >
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <FlaskConical className="h-3.5 w-3.5 text-[var(--fc-blue)]" />
          <span className="font-semibold text-[var(--fc-text)]">
            Research Attempt
          </span>
          <span className="fc-pill fc-pill-neutral fc-mono">
            {activeDetail.attempt_id}
          </span>
          <span className="fc-pill fc-pill-blue fc-mono">
            {contract?.mode ? `Type ${contract.mode}` : "SPIKE"} ·{" "}
            {activeDetail.backend}
          </span>
          <span className="fc-pill fc-pill-neutral fc-mono">
            {activeDetail.substate}
          </span>
          {audit?.finding ? (
            <span
              data-research-finding={audit.finding}
              className={`fc-pill fc-mono uppercase ${findingToneClass(audit.finding)}`}
            >
              {audit.finding}
            </span>
          ) : null}
          {audit?.reusable_patch ? (
            <span className="fc-pill fc-pill-emerald">Reusable Patch</span>
          ) : null}
        </div>
        <span className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
          run {activeDetail.run_id} · epoch {activeDetail.epoch} · rev{" "}
          {activeDetail.active_revision ?? 0}
        </span>
      </div>

      {/* Hypothesis & Plain-Language H0/H1 Restatement */}
      {contract ? (
        <div
          data-testid="research-hypothesis-box"
          className="fc-panel space-y-1.5 p-3"
        >
          <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--fc-text-muted)]">
            Hypothesis &amp; Framing
          </div>
          <div className="text-xs font-medium text-[var(--fc-text)]">
            {contract.question}
          </div>
          {contract.mode === "C" ? (
            <div className="grid gap-2 pt-1 sm:grid-cols-2">
              <div className="fc-panel-muted p-2">
                <div className="text-[10.5px] font-semibold uppercase text-[var(--fc-text-muted)]">
                  Baseline (H0)
                </div>
                <div className="mt-0.5 text-xs text-[var(--fc-text-secondary)]">
                  {contract.baseline_h0}
                </div>
              </div>
              <div className="fc-panel-muted p-2">
                <div className="text-[10.5px] font-semibold uppercase text-[var(--fc-text-muted)]">
                  Intervention (H1)
                </div>
                <div className="mt-0.5 text-xs text-[var(--fc-text-secondary)]">
                  {contract.intervention_h1}
                </div>
              </div>
              {contract.falsifier ? (
                <div className="fc-panel-muted sm:col-span-2 p-2">
                  <div className="text-[10.5px] font-semibold uppercase text-[var(--fc-text-muted)]">
                    Falsifier
                  </div>
                  <div className="mt-0.5 text-xs text-[var(--fc-text-secondary)]">
                    {contract.falsifier}
                  </div>
                </div>
              ) : null}
            </div>
          ) : contract.mode === "B" ? (
            <div className="fc-mono flex flex-wrap items-center gap-2 pt-1 text-[11px] text-[var(--fc-text-secondary)]">
              <span>metric: {contract.metric_name}</span>
              <span>direction: {contract.direction}</span>
              <span>unit: {contract.unit}</span>
              {contract.min_effect != null ? (
                <span>min_effect: {contract.min_effect}</span>
              ) : null}
            </div>
          ) : contract.decision_blocked ? (
            <div className="pt-1 text-xs text-[var(--fc-text-secondary)]">
              <span className="font-medium text-[var(--fc-text-muted)]">
                Decision blocked:{" "}
              </span>
              {contract.decision_blocked}
            </div>
          ) : null}
        </div>
      ) : null}

      {/* Claimed vs Observed Replay Comparison */}
      {replay ? (
        <div
          data-testid="research-replay-comparison"
          className="fc-panel space-y-2 p-3"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[var(--fc-text-muted)]">
              <BarChart3 className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
              <span>Claimed vs Observed Independent Replay</span>
            </div>
            {replay.metric_name ? (
              <span className="fc-pill fc-pill-neutral fc-mono !text-[10.5px]">
                {replay.metric_name}
                {replay.unit ? ` (${replay.unit})` : ""}
                {replay.direction ? ` · ${replay.direction}` : ""}
              </span>
            ) : null}
          </div>

          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            <div className="fc-panel-muted p-2">
              <div className="text-[10px] text-[var(--fc-text-muted)]">
                Best Claimed
              </div>
              <div className="fc-mono mt-0.5 text-xs font-semibold">
                {formatScore(replay.best_claimed_score)}
              </div>
            </div>
            <div className="fc-panel-muted p-2">
              <div className="text-[10px] text-[var(--fc-text-muted)]">
                Observed H0 Mean
              </div>
              <div className="fc-mono mt-0.5 text-xs font-semibold">
                {formatScore(replay.baseline_mean)}
              </div>
            </div>
            <div className="fc-panel-muted p-2">
              <div className="text-[10px] text-[var(--fc-text-muted)]">
                Observed H1 Mean
              </div>
              <div className="fc-mono mt-0.5 text-xs font-semibold">
                {formatScore(replay.candidate_mean)}
              </div>
            </div>
            <div className="fc-panel-muted p-2">
              <div className="text-[10px] text-[var(--fc-text-muted)]">
                Effect (95% CI)
              </div>
              <div className="fc-mono mt-0.5 text-xs font-semibold">
                {formatScore(replay.effect)}
                {replay.ci_low != null && replay.ci_high != null
                  ? ` [${formatScore(replay.ci_low)}, ${formatScore(replay.ci_high)}]`
                  : ""}
              </div>
            </div>
          </div>

          {(replay.baseline_invocations ?? 0) > 0 ||
          (replay.candidate_invocations ?? 0) > 0 ? (
            <div className="fc-mono text-[11px] text-[var(--fc-text-muted)]">
              Paired replay invocations: H0={replay.baseline_invocations ?? 0} ·
              H1={replay.candidate_invocations ?? 0}
            </div>
          ) : null}

          {(replay.falsifiers_triggered ?? []).length > 0 ? (
            <div className="rounded border border-[var(--fc-rose-border)] bg-[var(--fc-rose-bg)] p-2 text-[11px] text-[var(--fc-rose)]">
              <span className="font-semibold">Falsifiers triggered: </span>
              {replay.falsifiers_triggered!.join("; ")}
            </div>
          ) : null}

          {(replay.critical_slice_regressions ?? []).length > 0 ? (
            <div className="rounded border border-[var(--fc-amber-border)] bg-[var(--fc-amber-bg)] p-2 text-[11px] text-[var(--fc-amber)]">
              <span className="font-semibold">Critical slice regressions: </span>
              {replay.critical_slice_regressions!.join("; ")}
            </div>
          ) : null}
        </div>
      ) : null}

      {/* Trial Trajectory Curve + Table */}
      {trials.length > 0 ? (
        <div className="space-y-2">
          <div className="flex items-center justify-between text-[11px]">
            <span className="font-semibold uppercase tracking-wider text-[var(--fc-text-muted)]">
              Trial Trajectory ({activeDetail.kept_count ?? 0}/
              {activeDetail.trials_total ?? trials.length} kept)
            </span>
            {activeDetail.trials_truncated ? (
              <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                Showing first {trials.length} of {activeDetail.trials_total}
              </span>
            ) : null}
          </div>

          <TrialTrajectoryChart
            trials={trials}
            direction={replay?.direction ?? contract?.direction}
          />

          <div className="overflow-x-auto rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)]">
            <table className="w-full border-collapse text-left text-[11px]">
              <thead className="fc-hairline-b bg-[var(--fc-surface-recessed)] text-[10.5px] text-[var(--fc-text-muted)]">
                <tr>
                  <th className="px-2.5 py-1.5 font-semibold">Seq</th>
                  <th className="px-2.5 py-1.5 font-semibold">Trial ID</th>
                  <th className="px-2.5 py-1.5 font-semibold">State</th>
                  <th className="px-2.5 py-1.5 font-semibold text-right">
                    Claimed Score
                  </th>
                  <th className="px-2.5 py-1.5 font-semibold text-right">
                    Seed
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--fc-border)] fc-mono">
                {trials.slice(0, 25).map((tr) => (
                  <tr key={`${tr.seq}-${tr.trial_id}`}>
                    <td className="px-2.5 py-1">{tr.seq}</td>
                    <td className="px-2.5 py-1">{tr.trial_id}</td>
                    <td className="px-2.5 py-1">{tr.state}</td>
                    <td className="px-2.5 py-1 text-right">
                      {formatScore(tr.claimed_score)}
                    </td>
                    <td className="px-2.5 py-1 text-right">
                      {tr.seed != null ? tr.seed : "-"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ) : null}

      {/* Budget Burn Bar */}
      {budget ? (
        <div
          data-testid="research-budget-panel"
          className="fc-panel space-y-2 p-3"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[var(--fc-text-muted)]">
              <Gauge className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
              <span>Budget Burn</span>
            </div>
            <div className="fc-mono flex items-center gap-2 text-[11px]">
              {utilPct ? (
                <span
                  className={`fc-pill ${budgetOver ? "fc-pill-rose" : "fc-pill-blue"} !text-[10.5px]`}
                >
                  {utilPct} peak utilization
                </span>
              ) : null}
              {(budget.unknown_allocations_count ?? 0) > 0 ? (
                <span className="fc-pill fc-pill-rose !text-[10.5px]">
                  {budget.unknown_allocations_count} unknown hold
                </span>
              ) : null}
            </div>
          </div>

          <div className="fc-meter-track !h-2">
            <div
              style={{
                width: `${utilBarWidth}%`,
                backgroundColor: budgetOver
                  ? "var(--fc-rose)"
                  : "var(--fc-blue)",
              }}
            />
          </div>

          <div className="fc-mono flex flex-wrap gap-x-3.5 gap-y-1 text-[11px] text-[var(--fc-text-secondary)]">
            <span>
              wall {budget.settled?.wall_seconds ?? 0}/
              {budget.reserved?.wall_seconds ?? 0}s
            </span>
            {(budget.reserved?.trials ?? 0) > 0 ||
            (budget.settled?.trials ?? 0) > 0 ? (
              <span>
                trials {budget.settled?.trials ?? 0}/
                {budget.reserved?.trials ?? 0}
              </span>
            ) : null}
            {(budget.reserved?.tokens ?? 0) > 0 ||
            (budget.settled?.tokens ?? 0) > 0 ? (
              <span>
                tokens {budget.settled?.tokens ?? 0}/
                {budget.reserved?.tokens ?? 0}
              </span>
            ) : null}
            {(budget.reserved?.gpu_seconds ?? 0) > 0 ||
            (budget.settled?.gpu_seconds ?? 0) > 0 ? (
              <span>
                gpu {budget.settled?.gpu_seconds ?? 0}/
                {budget.reserved?.gpu_seconds ?? 0}s
              </span>
            ) : null}
            <span>
              output {formatBytes(budget.settled?.output_bytes)}/
              {formatBytes(budget.reserved?.output_bytes)}
            </span>
            <span>peak workers {budget.peak_parallelism ?? 0}</span>
          </div>
        </div>
      ) : null}

      {/* Deterministic Vetoes & 0-Lessons Auditor / Skeptic Flags */}
      {audit ? (
        <div
          data-testid="research-audit-panel"
          className="fc-panel space-y-2 p-3"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[var(--fc-text-muted)]">
              <ShieldOff className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
              <span>Anti-Cheat Audit &amp; 0-Lessons Skeptic</span>
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              {audit.evidence_audit_complete === true ? (
                <span className="fc-pill fc-pill-emerald !text-[10.5px]">
                  <ShieldCheck className="h-3 w-3" />
                  Audit Complete
                </span>
              ) : audit.evidence_audit_complete === false ? (
                <span className="fc-pill fc-pill-rose !text-[10.5px]">
                  <AlertTriangle className="h-3 w-3" />
                  Audit Incomplete (PROMOTE blocked)
                </span>
              ) : null}
              {audit.skeptic_agrees === false ? (
                <span className="fc-pill fc-pill-rose !text-[10.5px]">
                  Skeptic Disagrees
                  {audit.skeptic_downgrade &&
                  audit.skeptic_downgrade !== "none"
                    ? ` -> ${audit.skeptic_downgrade}`
                    : ""}
                </span>
              ) : audit.skeptic_agrees === true ? (
                <span className="fc-pill fc-pill-emerald !text-[10.5px]">
                  <CheckCircle2 className="h-3 w-3" />
                  0-Lessons Skeptic Confirmed
                </span>
              ) : null}
            </div>
          </div>

          {vetoes.length > 0 ? (
            <div
              data-testid="research-deterministic-vetoes"
              className="space-y-1 rounded border border-[var(--fc-rose-border)] bg-[var(--fc-rose-bg)] p-2.5 text-[11px] text-[var(--fc-rose)]"
            >
              <div className="flex items-center gap-1 font-semibold">
                <ShieldAlert className="h-3.5 w-3.5 shrink-0" />
                <span>Deterministic Vetoes ({vetoes.length})</span>
              </div>
              <ul className="m-0 list-disc space-y-0.5 pl-4">
                {vetoes.map((veto, idx) => (
                  <li key={`${idx}-${veto}`}>{veto}</li>
                ))}
              </ul>
            </div>
          ) : null}

          {audit.rationale ? (
            <div className="text-xs text-[var(--fc-text-secondary)]">
              {audit.rationale}
            </div>
          ) : null}

          {audit.auditor_summary ? (
            <div className="fc-panel-muted p-2 text-[11px]">
              <span className="font-semibold text-[var(--fc-text)]">
                0-Lessons Auditor:{" "}
              </span>
              <span className="text-[var(--fc-text-secondary)]">
                {audit.auditor_summary}
              </span>
            </div>
          ) : null}

          {audit.skeptic_summary ? (
            <div className="fc-panel-muted p-2 text-[11px]">
              <span className="font-semibold text-[var(--fc-text)]">
                0-Lessons Skeptic:{" "}
              </span>
              <span className="text-[var(--fc-text-secondary)]">
                {audit.skeptic_summary}
              </span>
            </div>
          ) : null}

          {audit.audit_sha ||
          audit.auditor_report_sha ||
          audit.skeptic_report_sha ? (
            <div className="fc-mono flex flex-wrap gap-x-3 gap-y-1 text-[10.5px] text-[var(--fc-text-muted)]">
              {audit.audit_sha ? (
                <span>audit {audit.audit_sha.slice(0, 12)}</span>
              ) : null}
              {audit.auditor_report_sha ? (
                <span>auditor {audit.auditor_report_sha.slice(0, 12)}</span>
              ) : null}
              {audit.skeptic_report_sha ? (
                <span>skeptic {audit.skeptic_report_sha.slice(0, 12)}</span>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}

      {/* Immutable Decision History */}
      {decisions.length > 0 ? (
        <div
          data-testid="research-decision-history"
          className="fc-panel space-y-2 p-3"
        >
          <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[var(--fc-text-muted)]">
            <History className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
            <span>Immutable Decision History ({decisions.length})</span>
          </div>
          <div className="divide-y divide-[var(--fc-border)]">
            {decisions.map((dec) => (
              <div
                key={dec.decision_sha}
                className="space-y-1 py-2 first:pt-0 last:pb-0"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="fc-pill fc-pill-accent fc-mono !text-[10.5px]">
                      rev {dec.revision} · {dec.action}
                      {dec.target_kind ? ` -> ${dec.target_kind}` : ""}
                    </span>
                    <span className="fc-pill fc-pill-neutral fc-mono !text-[10.5px]">
                      {dec.status}
                    </span>
                    {dec.actor ? (
                      <span className="fc-mono text-[11px] text-[var(--fc-text-secondary)]">
                        @{dec.actor}
                      </span>
                    ) : null}
                  </div>
                  <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                    {dec.decision_sha.slice(0, 12)}
                    {dec.created_at
                      ? ` · ${formatRelativeTime(dec.created_at) ?? dec.created_at}`
                      : ""}
                  </span>
                </div>
                {dec.reason ? (
                  <div className="text-[11px] text-[var(--fc-text-secondary)]">
                    {dec.reason}
                  </div>
                ) : null}
              </div>
            ))}
          </div>
        </div>
      ) : null}

      {/* Bounded Redacted Report Excerpt (raw HTML & remote images disabled) */}
      {activeDetail.report_excerpt?.trim() ? (
        <div
          data-testid="research-report-excerpt"
          className="space-y-1.5"
        >
          <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--fc-text-muted)]">
            Redacted Evidence Report Excerpt
          </div>
          <MarkdownContent markdown={activeDetail.report_excerpt} />
        </div>
      ) : null}

      {/* Copyable Read-Only Gate #5 CLI Callouts */}
      {activeDetail.suggested_preview_cli || activeDetail.suggested_decide_cli ? (
        <div
          data-testid="research-cli-callouts"
          className="space-y-2 rounded-md border border-[var(--fc-amber-border)] bg-[var(--fc-amber-bg)] p-3"
        >
          <div className="text-[11px] font-semibold text-[var(--fc-amber)]">
            Gate #5 Read-Only CLI Commands (Preview then Decide)
          </div>
          {activeDetail.suggested_preview_cli ? (
            <CopyCommand command={activeDetail.suggested_preview_cli} compact />
          ) : null}
          {activeDetail.suggested_decide_cli ? (
            <CopyCommand command={activeDetail.suggested_decide_cli} compact />
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

interface ResearchPortfolioPanelProps {
  portfolio: ResearchPortfolioSummary | null | undefined;
}

export function ResearchPortfolioPanel({
  portfolio,
}: ResearchPortfolioPanelProps) {
  if (!portfolio) return null;

  const totalAttempts = portfolio.total_attempts ?? 0;
  const auditedDecisions = portfolio.audited_decisions_count ?? 0;
  const claimedWins = portfolio.claimed_wins_count ?? 0;
  const confirmed = portfolio.independently_confirmed_count ?? 0;
  const invalidVetoes = portfolio.invalid_veto_count ?? 0;
  const falsified = portfolio.falsified_count ?? 0;
  const inconclusive = portfolio.inconclusive_count ?? 0;
  const budgetDiscrepancies = portfolio.budget_discrepancy_count ?? 0;
  const activeResearchLessons = portfolio.active_research_lessons_count ?? 0;
  const lessonReversals = portfolio.research_lesson_reversal_count ?? 0;

  return (
    <section
      data-testid="research-portfolio-panel"
      aria-label="Research Portfolio Telemetry"
      className="fc-panel overflow-hidden"
    >
      <header className="fc-hairline-b flex flex-wrap items-center justify-between gap-2 px-4 py-3">
        <div className="flex items-center gap-2">
          <FlaskConical className="h-4 w-4 text-[var(--fc-blue)]" />
          <div>
            <div className="text-xs font-semibold">
              Research SPIKE Portfolio (Isolated from Delivery KPIs)
            </div>
            <div className="text-[11px] text-[var(--fc-text-muted)]">
              Honest audit &amp; anti-cheat accounting — research runs never
              contaminate delivery merge or review metrics
            </div>
          </div>
        </div>
        <span className="fc-pill fc-pill-neutral fc-mono">
          {totalAttempts} attempt{totalAttempts === 1 ? "" : "s"}
        </span>
      </header>

      <div className="grid gap-3 bg-[var(--fc-surface-recessed)] p-4 sm:grid-cols-2 lg:grid-cols-5">
        <div className="fc-card p-3">
          <div className="text-[11px] text-[var(--fc-text-muted)]">
            Attempts / Audited Decisions
          </div>
          <div className="fc-mono mt-1 text-lg font-semibold">
            {totalAttempts} / {auditedDecisions}
          </div>
        </div>

        <div className="fc-card p-3">
          <div className="text-[11px] text-[var(--fc-text-muted)]">
            Claimed Wins vs Confirmed
          </div>
          <div className="fc-mono mt-1 text-lg font-semibold text-[var(--fc-emerald)]">
            {claimedWins} / {confirmed}
          </div>
        </div>

        <div className="fc-card p-3">
          <div className="text-[11px] text-[var(--fc-text-muted)]">
            Falsified / Inconclusive
          </div>
          <div className="fc-mono mt-1 text-lg font-semibold">
            {falsified} / {inconclusive}
          </div>
        </div>

        <div className="fc-card p-3">
          <div className="text-[11px] text-[var(--fc-text-muted)]">
            Invalid Vetoes / Budget Discrepancies
          </div>
          <div
            className={`fc-mono mt-1 text-lg font-semibold ${
              invalidVetoes > 0 || budgetDiscrepancies > 0
                ? "text-[var(--fc-rose)]"
                : ""
            }`}
          >
            {invalidVetoes} / {budgetDiscrepancies}
          </div>
        </div>

        <div className="fc-card p-3">
          <div className="text-[11px] text-[var(--fc-text-muted)]">
            Research Lessons (Active / Reversed)
          </div>
          <div className="fc-mono mt-1 text-lg font-semibold">
            {activeResearchLessons} / {lessonReversals}
          </div>
        </div>
      </div>
    </section>
  );
}
