import { AlertTriangle, ChevronDown, ChevronRight } from "lucide-react";
import type { AnnotatedFinding, FindingDelta } from "../utils/convergence";
import { StatusBadge } from "./StatusBadge";

const DELTA_BADGE: Record<
  Exclude<FindingDelta, "filtered">,
  { label: string; className: string }
> = {
  fixed: { label: "Fixed in next round", className: "fc-pill fc-pill-emerald" },
  recurred: { label: "Recurred", className: "fc-pill fc-pill-amber" },
  escalated: { label: "Escalated", className: "fc-pill fc-pill-rose" },
  new: { label: "New", className: "fc-pill fc-pill-blue" },
  open: { label: "Open", className: "fc-pill fc-pill-neutral" },
};

const DISPOSITION_BADGE: Record<
  string,
  { label: string; className: string }
> = {
  refuted_by_verifier: {
    label: "Refuted by Verifier",
    className: "fc-pill fc-pill-neutral",
  },
  refuted_by_poc: {
    label: "Refuted by PoC",
    className: "fc-pill fc-pill-neutral",
  },
  downgraded_out_of_scope: {
    label: "Downgraded OOS",
    className: "fc-pill fc-pill-neutral",
  },
  confirmed_by_poc: {
    label: "Confirmed by PoC",
    className: "fc-pill fc-pill-rose",
  },
};

interface FindingRowProps {
  item: AnnotatedFinding;
  isExpanded: boolean;
  onToggle: () => void;
}

export function FindingRow({ item, isExpanded, onToggle }: FindingRowProps) {
  const { finding, delta, isFiltered, previousSeverity } = item;
  const disposition = finding.disposition ?? "active";
  const dispositionMeta =
    disposition !== "active" ? DISPOSITION_BADGE[disposition] : null;
  const deltaMeta = delta !== "filtered" ? DELTA_BADGE[delta] : null;

  const wasBlocking =
    finding.original_severity === "blocker" ||
    finding.original_severity === "major";
  const isElevatedDowngrade = isFiltered && wasBlocking;
  const isInconclusivePoc = finding.poc_status === "inconclusive";

  return (
    <div
      className={`rounded-md border bg-[var(--fc-surface)] transition-colors ${
        isElevatedDowngrade || isInconclusivePoc
          ? "border-[var(--fc-amber)]"
          : isFiltered
            ? "border-[var(--fc-border)] opacity-80"
            : "border-[var(--fc-border)]"
      }`}
    >
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={isExpanded}
        className="flex w-full cursor-pointer flex-wrap items-center justify-between gap-2 border-0 bg-transparent px-3 py-2 text-left hover:bg-[var(--fc-surface-recessed)]"
      >
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          {isExpanded ? (
            <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[var(--fc-text-muted)]" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[var(--fc-text-muted)]" />
          )}
          <StatusBadge value={finding.severity} variant="severity" />
          <span className="fc-pill fc-pill-neutral">{finding.category}</span>
          {finding.file_path ? (
            <code className="fc-mono text-[11px] text-[var(--fc-text-secondary)]">
              {finding.file_path}
              {finding.line ? `:${finding.line}` : ""}
            </code>
          ) : null}
          <span className="truncate text-xs font-medium text-[var(--fc-text)]">
            {finding.title}
          </span>
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          {isElevatedDowngrade && finding.original_severity ? (
            <span className="fc-pill fc-pill-amber fc-mono !text-[10.5px]">
              <AlertTriangle className="h-2.5 w-2.5" />
              Was {finding.original_severity.toUpperCase()}
            </span>
          ) : null}
          {isInconclusivePoc ? (
            <span className="fc-pill fc-pill-rose fc-mono !text-[10.5px]">
              Inconclusive PoC
            </span>
          ) : null}
          {deltaMeta ? (
            <span className={`${deltaMeta.className} !text-[10.5px]`}>
              {deltaMeta.label}
            </span>
          ) : null}
          {dispositionMeta ? (
            <span className={`${dispositionMeta.className} !text-[10.5px]`}>
              {dispositionMeta.label}
            </span>
          ) : null}
        </div>
      </button>

      {isExpanded && (
        <div className="fc-hairline-t space-y-2 bg-[var(--fc-surface-recessed)] px-3.5 py-2.5 text-xs">
          {finding.detail ? (
            <div className="text-[var(--fc-text-secondary)]">
              {finding.detail}
            </div>
          ) : null}

          {previousSeverity && delta === "escalated" ? (
            <div className="fc-mono text-[11px] text-[var(--fc-rose)]">
              Severity escalated: {previousSeverity} → {finding.severity}
            </div>
          ) : null}

          {finding.spec_clause ? (
            <div className="text-[11px] text-[var(--fc-text-secondary)]">
              <span className="font-medium text-[var(--fc-text-muted)]">
                Spec clause:{" "}
              </span>
              <span className="fc-mono">{finding.spec_clause}</span>
            </div>
          ) : null}

          {finding.evidence_trace ? (
            <pre className="fc-panel-muted fc-mono m-0 overflow-x-auto p-2 text-[11px] leading-relaxed text-[var(--fc-text-secondary)]">
              {finding.evidence_trace}
            </pre>
          ) : null}

          {disposition !== "active" &&
          (finding.original_severity || finding.disposition_reason) ? (
            <div className="fc-panel-muted space-y-1 p-2 text-[11px]">
              {finding.original_severity ? (
                <div>
                  <span className="font-medium text-[var(--fc-text-muted)]">
                    Original severity:{" "}
                  </span>
                  <span className="fc-mono uppercase">
                    {finding.original_severity}
                  </span>
                </div>
              ) : null}
              {finding.disposition_reason ? (
                <div>
                  <span className="font-medium text-[var(--fc-text-muted)]">
                    Disposition reason:{" "}
                  </span>
                  <span className="text-[var(--fc-text-secondary)]">
                    {finding.disposition_reason}
                  </span>
                </div>
              ) : null}
            </div>
          ) : null}

          {finding.origin_finding_id ? (
            <div className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
              origin_finding_id: {finding.origin_finding_id}
            </div>
          ) : null}
        </div>
      )}
    </div>
  );
}
