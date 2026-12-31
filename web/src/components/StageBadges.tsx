import { Cpu, FlaskConical, Laptop, Server } from "lucide-react";
import type { RunRecord, SpecView } from "../api/client";

interface SpecStageBadgeProps {
  spec: Pick<
    SpecView,
    | "handoff_stage"
    | "handoff_state"
    | "executor_host"
    | "active_gate"
    | "handoff"
    | "latest_run_phase"
    | "research_summary"
  >;
  compact?: boolean;
}

export function SpecStageBadge({ spec, compact = false }: SpecStageBadgeProps) {
  const stage = spec.handoff_stage ?? spec.handoff?.stage ?? null;
  const host = spec.executor_host ?? spec.handoff?.executor_host ?? null;

  const sizeClass = compact ? "!text-[10px]" : "";
  const iconClass = compact ? "h-2.5 w-2.5 shrink-0" : "h-3 w-3 shrink-0";

  if (stage === "dispatch" || stage === "handoff") {
    const label = host ? `Local Dispatch · ${host}` : "Local Dispatch";
    const isFailed =
      spec.handoff_state === "needs_human" || spec.active_gate != null;
    return (
      <span
        className={`fc-pill fc-mono ${isFailed ? "fc-pill-rose" : "fc-pill-blue"} ${sizeClass}`}
      >
        <Laptop className={iconClass} />
        <span className="truncate">{label}</span>
      </span>
    );
  }

  if (stage === "converge") {
    const label = host ? `Shared Converge · ${host}` : "Shared Converge";
    return (
      <span className={`fc-pill fc-pill-accent fc-mono ${sizeClass}`}>
        <Server className={iconClass} />
        <span className="truncate">{label}</span>
      </span>
    );
  }

  if (spec.latest_run_phase === "researching") {
    const modeSuffix = spec.research_summary?.mode
      ? ` · Type ${spec.research_summary.mode}`
      : "";
    return (
      <span
        data-research-phase="researching"
        className={`fc-pill fc-pill-blue fc-mono ${sizeClass}`}
      >
        <FlaskConical className={iconClass} />
        <span className="truncate">Researching{modeSuffix}</span>
      </span>
    );
  }

  if (spec.latest_run_phase === "research_closed") {
    return (
      <span
        data-research-phase="research_closed"
        className={`fc-pill fc-pill-neutral fc-mono ${sizeClass}`}
      >
        <FlaskConical className={iconClass} />
        <span className="truncate">Research Closed</span>
      </span>
    );
  }

  return null;
}

interface AdeContextBadgesProps {
  provider?: string | null;
  workspaceRef?: string | null;
  sessionRef?: string | null;
  compact?: boolean;
  providerOnly?: boolean;
}

export function AdeContextBadges({
  provider,
  workspaceRef,
  sessionRef,
  compact = false,
  providerOnly = false,
}: AdeContextBadgesProps) {
  const hasWorkspace = !providerOnly && Boolean(workspaceRef);
  const hasSession = !providerOnly && Boolean(sessionRef);
  if (!provider && !hasWorkspace && !hasSession) return null;

  const sizeClass = compact ? "!text-[10px]" : "";
  const iconClass = compact ? "h-2.5 w-2.5 shrink-0" : "h-3 w-3 shrink-0 opacity-70";

  return (
    <>
      {provider ? (
        <span className={`fc-pill fc-pill-neutral fc-mono ${sizeClass}`}>
          <Cpu className={iconClass} />
          ADE: {provider}
        </span>
      ) : null}
      {hasWorkspace ? (
        <span className={`fc-pill fc-pill-neutral fc-mono ${sizeClass}`}>
          ws: {workspaceRef}
        </span>
      ) : null}
      {hasSession ? (
        <span className={`fc-pill fc-pill-neutral fc-mono ${sizeClass}`}>
          session: {sessionRef}
        </span>
      ) : null}
    </>
  );
}

interface RunStageBadgeProps {
  run: Pick<RunRecord, "stage" | "executor_host" | "phase">;
}

export function RunStageBadge({ run }: RunStageBadgeProps) {
  const stage = run.stage ?? "full";
  const host = run.executor_host ?? null;

  if (run.phase === "researching") {
    return (
      <span
        data-research-phase="researching"
        className="fc-pill fc-pill-blue fc-mono !text-[10px]"
      >
        <FlaskConical className="h-2.5 w-2.5" />
        {host ? `Researching · ${host}` : "Researching"}
      </span>
    );
  }
  if (run.phase === "research_closed") {
    return (
      <span
        data-research-phase="research_closed"
        className="fc-pill fc-pill-neutral fc-mono !text-[10px]"
      >
        <FlaskConical className="h-2.5 w-2.5" />
        {host ? `Research Closed · ${host}` : "Research Closed"}
      </span>
    );
  }
  if (stage === "dispatch") {
    return (
      <span className="fc-pill fc-pill-blue fc-mono !text-[10px]">
        <Laptop className="h-2.5 w-2.5" />
        {host ? `Local Dispatch · ${host}` : "Local Dispatch"}
      </span>
    );
  }
  if (stage === "converge") {
    return (
      <span className="fc-pill fc-pill-accent fc-mono !text-[10px]">
        <Server className="h-2.5 w-2.5" />
        {host ? `Shared Converge · ${host}` : "Shared Converge"}
      </span>
    );
  }
  if (host) {
    return (
      <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
        <Server className="h-2.5 w-2.5" />
        {host}
      </span>
    );
  }
  return null;
}
