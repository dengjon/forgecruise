import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FileCode2,
  ShieldAlert,
  ShieldCheck,
  XCircle,
} from "lucide-react";
import { useState } from "react";
import type { EvidenceBrief, FileDiffStat, RiskAuditItem } from "../api/client";

interface EvidenceBriefCardProps {
  brief: EvidenceBrief;
  diffStats: FileDiffStat[];
  onOpenFiles: () => void;
}

const RISK_PILL: Record<string, { label: string; className: string }> = {
  high: { label: "HIGH RISK", className: "fc-pill fc-pill-rose fc-mono" },
  medium: { label: "MEDIUM RISK", className: "fc-pill fc-pill-amber fc-mono" },
  low: { label: "LOW RISK", className: "fc-pill fc-pill-emerald fc-mono" },
};

const AUDIT_KIND_LABEL: Record<RiskAuditItem["kind"], string> = {
  downgraded_blocker: "Downgraded Blocker",
  inconclusive_poc: "Inconclusive PoC",
  path_violation: "Path Violation",
  protected_path_touched: "Protected Path",
  verify_failed: "Verify Failed",
  architecture_drift: "Architecture Drift",
  high_blast_radius: "High Blast Radius",
};

export function EvidenceBriefCard({
  brief,
  diffStats,
  onOpenFiles,
}: EvidenceBriefCardProps) {
  const [criteriaExpanded, setCriteriaExpanded] = useState(false);
  const [auditExpanded, setAuditExpanded] = useState(true);

  const riskMeta = RISK_PILL[brief.risk_level ?? "low"] ?? RISK_PILL.low;
  const auditItems = brief.risk_audit_items ?? [];
  const highlights = brief.verify_highlights ?? [];
  const criteria = brief.acceptance_criteria ?? [];
  const changedLayers = brief.changed_layers ?? [];
  const totalAdditions = brief.total_additions ?? 0;
  const totalDeletions = brief.total_deletions ?? 0;

  return (
    <section
      data-testid="evidence-brief-card"
      aria-label="Human review evidence brief"
      className="fc-panel space-y-3 p-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <ShieldCheck className="h-4 w-4 text-[var(--fc-accent)]" />
          <h3 className="m-0 text-xs font-semibold text-[var(--fc-text)]">
            Evidence Brief
          </h3>
          <span className={riskMeta.className}>{riskMeta.label}</span>
          {(brief.downgraded_blocking_count ?? 0) > 0 && (
            <span className="fc-pill fc-pill-amber fc-mono !text-[10.5px]">
              {brief.downgraded_blocking_count} downgraded blocker
              {brief.downgraded_blocking_count === 1 ? "" : "s"}
            </span>
          )}
          {(brief.inconclusive_poc_count ?? 0) > 0 && (
            <span className="fc-pill fc-pill-rose fc-mono !text-[10.5px]">
              {brief.inconclusive_poc_count} inconclusive PoC
            </span>
          )}
        </div>

        <button
          type="button"
          onClick={onOpenFiles}
          className="fc-btn !px-2 !py-0.5 fc-mono !text-[11px]"
        >
          <FileCode2 className="h-3 w-3" />
          <span>
            +{totalAdditions} / -{totalDeletions}
            {diffStats.length > 0 ? ` · ${diffStats.length} file(s)` : ""}
          </span>
        </button>
      </div>

      {/* Deterministic Verification Truth Strip */}
      <div className="grid gap-2 sm:grid-cols-3">
        <div className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2 text-xs">
          <div className="text-[10.5px] font-medium text-[var(--fc-text-muted)]">
            Path Boundary Guard
          </div>
          <div className="mt-1 flex items-center gap-1.5 font-medium">
            {brief.path_boundary_passed === true ? (
              <>
                <CheckCircle2 className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
                <span className="text-[var(--fc-emerald)]">Clean</span>
              </>
            ) : brief.path_boundary_passed === false ? (
              <>
                <XCircle className="h-3.5 w-3.5 text-[var(--fc-rose)]" />
                <span className="text-[var(--fc-rose)]">Violation</span>
              </>
            ) : (
              <span className="text-[var(--fc-text-muted)]">Pending</span>
            )}
          </div>
        </div>

        <div className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2 text-xs">
          <div className="text-[10.5px] font-medium text-[var(--fc-text-muted)]">
            Deterministic Verify
          </div>
          <div className="mt-1 flex items-center gap-1.5 font-medium">
            {brief.verify_passed === true ? (
              <>
                <CheckCircle2 className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
                <span className="fc-mono text-[var(--fc-emerald)]">
                  Passed{brief.verify_exit_code != null ? ` (exit=${brief.verify_exit_code})` : ""}
                </span>
              </>
            ) : brief.verify_passed === false ? (
              <>
                <XCircle className="h-3.5 w-3.5 text-[var(--fc-rose)]" />
                <span className="fc-mono text-[var(--fc-rose)]">
                  Failed{brief.verify_exit_code != null ? ` (exit=${brief.verify_exit_code})` : ""}
                </span>
              </>
            ) : (
              <span className="text-[var(--fc-text-muted)]">Pending</span>
            )}
          </div>
        </div>

        <div className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2 text-xs">
          <div className="text-[10.5px] font-medium text-[var(--fc-text-muted)]">
            Changed Layers
          </div>
          <div className="mt-1 flex flex-wrap gap-1">
            {changedLayers.length > 0 ? (
              changedLayers.map((layer) => (
                <span
                  key={layer}
                  className="fc-pill fc-pill-neutral fc-mono !text-[10px]"
                >
                  {layer}
                </span>
              ))
            ) : (
              <span className="text-[var(--fc-text-muted)]">None recorded</span>
            )}
          </div>
        </div>
      </div>

      {/* Explicit Non-Silenced Risk & Downgrade Audit Section */}
      {auditItems.length > 0 && (
        <div
          data-testid="risk-audit-section"
          className="rounded-lg border border-[var(--fc-amber-border,var(--fc-border))] bg-[var(--fc-surface-recessed)] p-3"
        >
          <button
            type="button"
            onClick={() => setAuditExpanded((prev) => !prev)}
            aria-expanded={auditExpanded}
            className="flex w-full cursor-pointer items-center justify-between gap-2 border-0 bg-transparent p-0 text-left text-xs font-semibold text-[var(--fc-text)]"
          >
            <span className="inline-flex items-center gap-1.5">
              <ShieldAlert className="h-3.5 w-3.5 text-[var(--fc-rose)]" />
              <span>Risk &amp; Downgrade Audit ({auditItems.length})</span>
            </span>
            {auditExpanded ? (
              <ChevronDown className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
            )}
          </button>

          {auditExpanded && (
            <ul className="mt-2.5 m-0 list-none space-y-1.5 p-0">
              {auditItems.map((item, idx) => (
                <li
                  key={`${item.kind}-${item.finding_id ?? idx}`}
                  className="rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-2 text-xs"
                >
                  <div className="flex flex-wrap items-center gap-1.5">
                    <AlertTriangle
                      className={`h-3 w-3 shrink-0 ${
                        item.severity === "high"
                          ? "text-[var(--fc-rose)]"
                          : "text-[var(--fc-amber)]"
                      }`}
                    />
                    <span
                      className={`fc-pill fc-mono !text-[10px] ${
                        item.severity === "high"
                          ? "fc-pill-rose"
                          : item.severity === "medium"
                            ? "fc-pill-amber"
                            : "fc-pill-neutral"
                      }`}
                    >
                      {AUDIT_KIND_LABEL[item.kind] ?? item.kind}
                    </span>
                    {item.original_severity && item.disposition && (
                      <span className="fc-pill fc-pill-neutral fc-mono !text-[10px]">
                        {item.original_severity} → {item.disposition}
                      </span>
                    )}
                    {item.file_path && (
                      <code className="fc-mono text-[11px] text-[var(--fc-text-secondary)]">
                        {item.file_path}
                      </code>
                    )}
                    <span className="font-medium text-[var(--fc-text)]">
                      {item.title}
                    </span>
                  </div>
                  {item.detail && (
                    <div className="mt-1 pl-4 text-[11px] text-[var(--fc-text-secondary)]">
                      {item.detail}
                    </div>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      {/* Tail-Preserved Failure Highlights */}
      {highlights.length > 0 && (
        <div className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-2.5">
          <div className="text-[11px] font-semibold text-[var(--fc-rose)]">
            Failure Highlights
          </div>
          <pre className="fc-mono m-0 mt-1 overflow-x-auto text-[11px] leading-relaxed text-[var(--fc-text-secondary)]">
            {highlights.join("\n")}
          </pre>
        </div>
      )}

      {/* Spec Goal & Acceptance Criteria Alignment */}
      {(brief.spec_goal || criteria.length > 0) && (
        <div className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2 text-xs">
          <button
            type="button"
            onClick={() => setCriteriaExpanded((prev) => !prev)}
            aria-expanded={criteriaExpanded}
            className="flex w-full cursor-pointer items-center justify-between gap-2 border-0 bg-transparent p-0 text-left text-[11px] font-medium text-[var(--fc-text-secondary)]"
          >
            <span className="truncate">
              Spec Intent{brief.spec_title ? `: ${brief.spec_title}` : ""}
              {criteria.length > 0 ? ` (${criteria.length} criteria)` : ""}
            </span>
            {criteriaExpanded ? (
              <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[var(--fc-text-muted)]" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[var(--fc-text-muted)]" />
            )}
          </button>
          {criteriaExpanded && (
            <div className="mt-2 space-y-1.5 text-[11px] text-[var(--fc-text-secondary)]">
              {brief.spec_goal && <p className="m-0">{brief.spec_goal}</p>}
              {criteria.length > 0 && (
                <ul className="m-0 list-disc space-y-0.5 pl-4">
                  {criteria.map((c, idx) => (
                    <li key={idx}>{c}</li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
