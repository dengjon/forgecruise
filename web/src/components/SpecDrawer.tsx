import {
  ArrowDownRight,
  ArrowUpRight,
  ExternalLink,
  FileCode2,
  GitBranch,
  ShieldCheck,
  X,
} from "lucide-react";
import type { SpecView } from "../api/client";
import { CopyCommand } from "./CopyCommand";
import { StatusBadge } from "./StatusBadge";

interface SpecDrawerProps {
  spec: SpecView | null;
  onClose: () => void;
  onSelectSpec: (specId: string) => void;
  onOpenRun: (runId: string) => void;
}

export function SpecDrawer({
  spec,
  onClose,
  onSelectSpec,
  onOpenRun,
}: SpecDrawerProps) {
  if (!spec) return null;

  return (
    <div
      className="fixed inset-0 z-40 flex justify-end bg-black/45 backdrop-blur-[2px]"
      role="dialog"
      aria-label={`Spec details ${spec.id}`}
      onClick={onClose}
    >
      <aside
        className="flex h-full w-full max-w-xl flex-col overflow-y-auto border-l border-[var(--fc-border-strong)] bg-[var(--fc-surface)] p-5 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="fc-hairline-b flex items-start justify-between gap-3 pb-4">
          <div className="min-w-0">
            <div className="mb-1.5 flex flex-wrap items-center gap-2">
              <span className="fc-mono text-sm font-semibold">{spec.id}</span>
              <StatusBadge value={spec.kind} variant="kind" />
              <StatusBadge value={spec.status} variant="status" />
              {spec.active_gate ? (
                <StatusBadge value={spec.active_gate} variant="gate" />
              ) : null}
            </div>
            <h2 className="m-0 text-base font-semibold leading-snug">
              {spec.title}
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close spec drawer"
            className="fc-btn !p-1.5"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Human Gate / Suggested CLI Callout */}
        {(spec.active_gate || spec.suggested_cli) && (
          <div className="mt-4 space-y-2 rounded-md border border-[var(--fc-amber-border)] bg-[var(--fc-amber-bg)] p-3">
            {spec.active_gate ? (
              <div className="text-xs font-medium text-[var(--fc-amber)]">
                Needs You — {spec.gate_reason || "Human decision required to proceed."}
              </div>
            ) : (
              <div className="text-xs text-[var(--fc-text-secondary)]">
                Next CLI action
              </div>
            )}
            {spec.suggested_cli ? (
              <CopyCommand command={spec.suggested_cli} />
            ) : null}
          </div>
        )}

        {/* Metadata Grid */}
        <div className="mt-4 grid grid-cols-2 gap-3 text-xs">
          <div className="fc-panel-muted p-2.5">
            <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
              Target Branch
            </div>
            <div className="fc-mono flex items-center gap-1.5 font-medium">
              <GitBranch className="h-3.5 w-3.5 opacity-70" />
              <span>{spec.target_branch}</span>
            </div>
          </div>

          <div className="fc-panel-muted p-2.5">
            <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
              Contract File
            </div>
            <div className="fc-mono flex items-center gap-1.5 truncate font-medium">
              <FileCode2 className="h-3.5 w-3.5 shrink-0 opacity-70" />
              <span className="truncate" title={spec.file_path}>
                {spec.file_path}
              </span>
            </div>
          </div>

          <div className="fc-panel-muted p-2.5">
            <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
              Upfront Spec Review
            </div>
            <div className="flex items-center gap-1.5 font-medium">
              <ShieldCheck className="h-3.5 w-3.5 opacity-70" />
              <span>
                {spec.spec_review
                  ? spec.spec_approved
                    ? "Required (Approved)"
                    : "Required (Pending)"
                  : "Not required"}
              </span>
            </div>
          </div>

          <div className="fc-panel-muted p-2.5">
            <div className="mb-1 text-[11px] text-[var(--fc-text-muted)]">
              Latest Run / PR
            </div>
            <div className="flex items-center justify-between gap-2">
              <span className="fc-mono font-medium">
                {spec.latest_run_id ?? "No runs yet"}
                {spec.pr_number ? ` · PR #${spec.pr_number}` : ""}
              </span>
              {spec.latest_run_id ? (
                <button
                  type="button"
                  onClick={() => onOpenRun(spec.latest_run_id!)}
                  className="fc-btn !px-2 !py-0.5 !text-[11px]"
                >
                  <span>Inspect Run</span>
                  <ExternalLink className="h-3 w-3" />
                </button>
              ) : null}
            </div>
          </div>
        </div>

        {/* Dependency Navigation Pills */}
        <div className="mt-4 space-y-2.5">
          <div>
            <div className="mb-1 text-[11px] font-medium uppercase tracking-wider text-[var(--fc-text-muted)]">
              Upstream Dependencies (depends_on)
            </div>
            {spec.depends_on && spec.depends_on.length > 0 ? (
              <div className="flex flex-wrap gap-1.5">
                {spec.depends_on.map((depId) => {
                  const isUnmet = spec.unmet_dependencies?.includes(depId);
                  return (
                    <button
                      key={depId}
                      type="button"
                      onClick={() => onSelectSpec(depId)}
                      className={`fc-btn !px-2 !py-0.5 fc-mono !text-xs ${
                        isUnmet ? "border-[var(--fc-amber-border)]" : ""
                      }`}
                    >
                      <ArrowUpRight className="h-3 w-3 opacity-70" />
                      <span>{depId}</span>
                      {isUnmet ? (
                        <span className="text-[10px] text-[var(--fc-amber)]">
                          unmerged
                        </span>
                      ) : null}
                    </button>
                  );
                })}
              </div>
            ) : (
              <span className="text-xs text-[var(--fc-text-muted)]">
                None (root task)
              </span>
            )}
          </div>

          <div>
            <div className="mb-1 text-[11px] font-medium uppercase tracking-wider text-[var(--fc-text-muted)]">
              Downstream Dependents
            </div>
            {spec.dependents && spec.dependents.length > 0 ? (
              <div className="flex flex-wrap gap-1.5">
                {spec.dependents.map((childId) => (
                  <button
                    key={childId}
                    type="button"
                    onClick={() => onSelectSpec(childId)}
                    className="fc-btn !px-2 !py-0.5 fc-mono !text-xs"
                  >
                    <ArrowDownRight className="h-3 w-3 opacity-70" />
                    <span>{childId}</span>
                  </button>
                ))}
              </div>
            ) : (
              <span className="text-xs text-[var(--fc-text-muted)]">
                No downstream specs blocked on {spec.id}
              </span>
            )}
          </div>
        </div>

        {/* Path Boundaries */}
        <div className="mt-4 space-y-2">
          <div className="text-[11px] font-medium uppercase tracking-wider text-[var(--fc-text-muted)]">
            Execution Boundaries
          </div>
          <div className="fc-panel-muted space-y-1.5 p-2.5 text-xs">
            <div>
              <span className="text-[var(--fc-text-muted)]">Allowed paths: </span>
              {spec.allowed_paths && spec.allowed_paths.length > 0 ? (
                <span className="fc-mono">{spec.allowed_paths.join(", ")}</span>
              ) : (
                <span>Unrestricted outside protected_paths</span>
              )}
            </div>
            {spec.authorized_protected_paths &&
            spec.authorized_protected_paths.length > 0 ? (
              <div>
                <span className="text-[var(--fc-text-muted)]">
                  Authorized protected:{" "}
                </span>
                <span className="fc-mono">
                  {spec.authorized_protected_paths.join(", ")}
                </span>
              </div>
            ) : null}
            {spec.verify_cmd ? (
              <div>
                <span className="text-[var(--fc-text-muted)]">Verify override: </span>
                <code className="fc-mono">{spec.verify_cmd}</code>
              </div>
            ) : null}
          </div>
        </div>

        {/* Markdown Contract Body */}
        <div className="mt-4 flex-1">
          <div className="mb-1.5 text-[11px] font-medium uppercase tracking-wider text-[var(--fc-text-muted)]">
            Contract Body
          </div>
          <pre className="fc-panel-muted m-0 overflow-x-auto whitespace-pre-wrap p-3 text-xs leading-relaxed">
            {spec.body_markdown || "No markdown body provided."}
          </pre>
        </div>
      </aside>
    </div>
  );
}
