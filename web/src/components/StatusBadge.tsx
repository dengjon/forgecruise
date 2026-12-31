type Tone = "neutral" | "accent" | "blue" | "amber" | "emerald" | "rose";

interface StatusBadgeProps {
  value: string;
  variant?: "status" | "kind" | "gate" | "severity" | "lesson";
}

const GATE_LABELS: Record<string, string> = {
  spec_review_required: "Spec Review Required",
  path_boundary_violation: "Path Boundary Violation",
  circuit_breaker_tripped: "Circuit Breaker Tripped",
  awaiting_pr_approval: "Awaiting PR Approval",
  research_decision_required: "Needs Decision",
};

const DOT_COLORS: Record<Tone, string> = {
  neutral: "bg-[var(--fc-text-muted)]",
  accent: "bg-[var(--fc-accent)]",
  blue: "bg-[var(--fc-blue)]",
  amber: "bg-[var(--fc-amber)]",
  emerald: "bg-[var(--fc-emerald)]",
  rose: "bg-[var(--fc-rose)]",
};

function resolveTone(value: string, variant: StatusBadgeProps["variant"]): Tone {
  const key = value.toLowerCase();

  if (variant === "gate") {
    if (key === "path_boundary_violation" || key === "circuit_breaker_tripped") {
      return "rose";
    }
    return "amber";
  }

  if (variant === "severity") {
    if (key === "blocker" || key === "high") return "rose";
    if (key === "major" || key === "medium") return "amber";
    return "neutral";
  }

  if (variant === "lesson") {
    if (key === "active") return "emerald";
    if (key === "candidate") return "amber";
    if (key === "deprecated") return "rose";
    return "neutral";
  }

  if (variant === "kind") {
    if (key === "feat") return "accent";
    if (key === "fix") return "amber";
    if (key === "perf") return "emerald";
    if (key === "spike") return "blue";
    return "neutral";
  }

  if (
    [
      "coding",
      "in_review",
      "verifying",
      "merging",
      "researching",
      "active",
      "running",
    ].includes(key)
  ) {
    return "blue";
  }
  if (["needs_human", "review_required", "auto_fixing"].includes(key)) {
    return "amber";
  }
  if (["merged", "passed", "ok"].includes(key)) {
    return "emerald";
  }
  if (["failed", "aborted", "blocker"].includes(key)) {
    return "rose";
  }
  if (key === "research_closed") {
    return "neutral";
  }
  return "neutral";
}

export function StatusBadge({ value, variant = "status" }: StatusBadgeProps) {
  const tone = resolveTone(value, variant);
  const label =
    variant === "gate"
      ? GATE_LABELS[value] ?? value.replaceAll("_", " ")
      : value.replaceAll("_", " ");
  const showDot = variant === "status" || variant === "gate" || variant === "lesson";

  return (
    <span className={`fc-pill fc-pill-${tone} uppercase tracking-wider`}>
      {showDot && (
        <span className={`inline-block h-1.5 w-1.5 rounded-full ${DOT_COLORS[tone]}`} />
      )}
      {label}
    </span>
  );
}
